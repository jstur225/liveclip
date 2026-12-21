"""Formal V2 for new batches: publish existing 720p drafts before human review.

The draft modules retain their own cleanup, duration and visual contracts.
An uploaded receipt is historical review evidence: later human edits to 内容
must neither regenerate drafts nor approve a formal subtitle plan.
"""
from __future__ import annotations

import argparse
import copy
import sys

from . import review_draft as draft
from . import review_draft_subtitles as cleanup
from . import review_draft_duration as duration
from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json
from .config import ensure_utf8_stdout, feishu_configured
from .isolated_agent import fingerprint
from .topic_rounds import current_round

VERSION = "v2-test"
STATE_FILE = "state.json"
LOCK = ".formal-v2-drafts.lock"
RUNNING_STATES = {"preparing_review_drafts", "planning_review_draft_stickers",
                  "planning_review_draft_titles",
                  "rendering_review_drafts", "waiting_topic_review"}


def enabled(manifest):
    return (manifest.get("orchestration") or {}).get("workflowVersion", "v1") in (VERSION, "v3-fast")


def state_path(manifest):
    key = fingerprint(current_round(manifest))[0:20]
    return job_dir(manifest["batchId"]) / "formal-v2" / key / STATE_FILE


def _save(manifest, state):
    state["fingerprint"] = fingerprint({k: v for k, v in state.items() if k != "fingerprint"})
    write_json(state_path(manifest), state)


def load_state(manifest):
    path = state_path(manifest)
    if not path.exists():
        return None
    state = read_json(path)
    if (state.get("version") != 1 or state.get("phase") not in {"cleanup", "duration", "ready", "uploaded"}
            or state.get("batchId") != manifest["batchId"] or state.get("topicRound") != current_round(manifest)
            or state.get("fingerprint") != fingerprint({k: v for k, v in state.items() if k != "fingerprint"})):
        raise draft.ReviewDraftError("正式V2草稿断点范围或指纹不一致")
    if state.get("sourceIdentity") != cleanup.source_identity(manifest["batchId"]):
        raise draft.ReviewDraftError("正式V2草稿来源已变化，不能沿用本轮断点")
    return state


def require_uploaded(manifest, record_ids=None):
    """Gate human signals and new formal tasks, without rereading edited text."""
    if not enabled(manifest):
        return
    state = load_state(manifest)
    outputs = (state or {}).get("uploadedOutputs", [])
    uploaded = {x["recordId"] for x in outputs if x.get("fileToken")}
    if (not state or state.get("phase") != "uploaded" or not uploaded
            or uploaded != set(state.get("passedRecordIds", []))
            or len(uploaded) != len(outputs)
            or (record_ids is not None and not set(record_ids) <= uploaded)):
        raise draft.ReviewDraftError("正式V2须先完成本轮指定记录的草稿上传，再人工确认选题和字幕")


def _check_run(batch_id, run_id):
    manifest = read_manifest(batch_id)
    orch = manifest.get("orchestration") or {}
    if (not enabled(manifest) or manifest.get("stage") != "awaiting_selection"
            or orch.get("runId") != run_id or orch.get("state") not in RUNNING_STATES
            or orch.get("selectedIndexes") or (job_dir(batch_id) / ".reselect-pending.json").exists()):
        raise draft.ReviewDraftError("正式V2任务已暂停、切换或进入人工后续流程，停止草稿执行/发布")
    return manifest


def prepare(batch_id):
    """Resume paid cleanup and duration publication at their existing receipts."""
    from .workflow import workflow_lock
    manifest = read_manifest(batch_id)
    if manifest["orchestration"].get("feiyiMonthly"):
        raise draft.ReviewDraftError("菲一月运请使用全特效草稿入口")
    run_id = manifest["orchestration"]["runId"]
    with workflow_lock(batch_id, lock_name=LOCK, recover_stale=False):
        _check_run(batch_id, run_id)
        state = load_state(manifest)
        if state and state["phase"] in {"ready", "uploaded"}:
            return state
        if state is None:
            from . import subtitle_recheck as recheck
            if recheck.enabled(manifest) and (not recheck.artifact_is_current(batch_id)
                    or (feishu_configured() and not recheck.publication_is_current(batch_id))):
                raise draft.ReviewDraftError("正式V2须先完成原正式流程的选题字幕复核及回填，再准备草稿")
            rows, review_fp = draft.inventory(batch_id)
            state = {"version": 1, "batchId": batch_id, "topicRound": current_round(manifest),
                     "sourceIdentity": cleanup.source_identity(batch_id), "reviewFingerprint": review_fp,
                     "recordIds": [r["recordId"] for r in rows], "phase": "cleanup"}
            _save(manifest, state)
        if not state["recordIds"]:
            state.update(phase="ready", passedRecordIds=[], durationItems=[])
            _save(manifest, state)
            return state
        if state["phase"] == "cleanup":
            if not state.get("cleanupTaskFingerprint"):
                task = cleanup.prepare(batch_id, record_ids=state["recordIds"])
                state["cleanupTaskFingerprint"] = task["taskFingerprint"]
                _save(manifest, state)
            task, _ = cleanup.current_task(batch_id)
            if task["taskFingerprint"] != state["cleanupTaskFingerprint"] or task["recordIds"] != state["recordIds"]:
                raise draft.ReviewDraftError("正式V2独立清理任务已被替换，保留断点并停止")
            from .review_draft_subtitle_agent import run
            run(batch_id)
            _check_run(batch_id, run_id)
            cleanup.apply(batch_id, publish=True, publication_guard=lambda: _check_run(batch_id, run_id))
            # Persist before duration can change a record's verdict/status.
            state["phase"] = "duration"
            _save(manifest, state)
        _check_run(batch_id, run_id)
        result = duration.run(batch_id, record_ids=state["recordIds"], publish=True,
                              publication_guard=lambda: _check_run(batch_id, run_id))
        _check_run(batch_id, run_id)
        state.update(phase="ready", durationItems=result["items"],
                     passedRecordIds=[x["recordId"] for x in result["items"] if x["decision"] == "pass"])
        _save(manifest, state)
        return state


def segment_plans(ids, plans, indices):
    chosen = [p for p in plans if p['index'] in indices]
    if (not indices or any(type(i) is not int for i in indices)
            or len(set(ids)) != len(ids) or [p['recordId'] for p in plans] != ids
            or [p['index'] for p in chosen] != indices or len(chosen) >= len(ids)):
        raise draft.ReviewDraftError('分段范围无效')
    return chosen


def segment_layout(batch_id, rows, plans, request):
    from . import review_draft_sticker as st
    directory = job_dir(batch_id)
    task = read_json(directory / st.TASK)
    state = load_state(read_manifest(batch_id))
    if (state['phase'] != 'ready' or request['stateFingerprint'] != state['fingerprint']
            or task['recordIds'] != state['passedRecordIds'] or task['batchId'] != batch_id):
        raise draft.ReviewDraftError('分段请求过期')
    subset = segment_plans(state['passedRecordIds'], plans, [x['index'] for x in request['items']])
    if any(x.get('disabled') or x.get('blocked') for x in request['items']):
        raise draft.ReviewDraftError('分段不支持关闭或阻塞项')
    layout = st.apply_plans(batch_id, rows, plans, task, request, directory, dry_run=True, segment=subset)
    return st.validate_layout(batch_id, task, subset, layout, directory, fingerprint(plans))


def segment(batch_id, dry_run):
    from .workflow import workflow_lock
    with workflow_lock(batch_id, lock_name=LOCK, recover_stale=False):
        manifest = read_manifest(batch_id)
        run_id = manifest['orchestration']['runId']
        _check_run(batch_id, run_id)
        state = load_state(manifest)
        path = state_path(manifest).with_name('segment-request.json')
        request = read_json(path)
        def guard():
            _check_run(batch_id, run_id)
            if read_json(path) != request or load_state(read_manifest(batch_id)) != state:
                raise draft.ReviewDraftError('分段范围变化')
        draft.run(batch_id, record_ids=state['passedRecordIds'], publish=not dry_run,
                  publication_guard=guard, segment_request=request)
        guard()
        return state


def render(batch_id):
    from .workflow import workflow_lock
    manifest = read_manifest(batch_id)
    run_id = manifest["orchestration"]["runId"]
    with workflow_lock(batch_id, lock_name=LOCK, recover_stale=False):
        _check_run(batch_id, run_id)
        state = load_state(manifest)
        if state and state["phase"] == "uploaded":
            require_uploaded(manifest)
            return state
        if not state or state["phase"] != "ready" or not state["passedRecordIds"]:
            raise draft.ReviewDraftError("正式V2须先完成独立清理和60秒检查，再预检并渲染草稿")
        report = draft.run(batch_id, record_ids=state["passedRecordIds"], publish=True,
                           publication_guard=lambda: _check_run(batch_id, run_id))
        _check_run(batch_id, run_id)
        outputs = report.get("outputs", [])
        if (report.get("batchId") != batch_id or report.get("humanSubtitlesApproved") is not False
                or not report.get("complete") or len(outputs) != len(state["passedRecordIds"])
                or {x["recordId"] for x in outputs} != set(state["passedRecordIds"])
                or any(not x.get("fileToken") or not x.get("media", {}).get("sha256") for x in outputs)):
            raise draft.ReviewDraftError("正式V2草稿上传/回读未完整完成，继续保留制作断点")
        state.update(phase="uploaded", uploadedOutputs=copy.deepcopy(outputs),
                     draftReportFingerprint=fingerprint(report), humanSubtitlesApproved=False)
        _save(manifest, state)
        return state


def next_action(batch_id, manifest):
    """Emit existing commands/visual tasks, then stop for video-based review."""
    from .workflow import _agent, _command, _result
    from . import review_draft_sticker as stickers
    fast = manifest["orchestration"].get("workflowVersion") == "v3-fast"
    label = "V3" if fast else "正式V2"
    if (job_dir(batch_id) / LOCK).exists() or (job_dir(batch_id) / ".review-draft.lock").exists():
        return _result("wait_human", batch_id, "rendering_review_drafts", "formal_v2_running",
                       f"{label}草稿任务正在执行，等待本次执行完成。", waitingFor="running_process")
    state = load_state(manifest)
    if not state or state["phase"] not in {"ready", "uploaded"}:
        return _command(batch_id, "preparing_review_drafts", "formal_v2_prepare_drafts",
                        [sys.executable, "-m", "pipeline.formal_v2", "prepare", "--job", batch_id],
                        f"{label} 正在清理草稿字幕、回填并执行60秒正文检查。", background=True)
    if state["phase"] == "uploaded" or not state["passedRecordIds"]:
        count = len(state.get("uploadedOutputs", []))
        reply = (f"{label}已上传{count}条720P审核草稿。老师和剪辑请看视频审核，修改飞书“内容”。"
                 "选题通过后发送“选题好了”，字幕确认后发送“字幕精修好了”，再按原正式流程制作1080P视频。"
                 if count else f"{label}本轮没有可输出的草稿。请查看审核意见和清理后的正文时长。")
        return _result("wait_human", batch_id, "waiting_topic_review", "formal_v2_video_review", reply,
                       waitingFor="teacher", draftCount=count, humanSubtitlesApproved=False,
                       reportFile=str(state_path(manifest)))
    ids = state["passedRecordIds"]
    if fast:
        return _command(batch_id, "rendering_review_drafts", "fast_draft_delivery",
                        [sys.executable, "-m", "pipeline.draft_delivery", "--job", batch_id, "--publish"],
                        "逐条选择布局，生成并回读带贴片的审核草稿。", background=True)
    from . import review_draft_title_layout as title_layout
    if not title_layout.ready(batch_id, ids):
        action = _agent(batch_id, "planning_review_draft_titles", "formal_v2_draft_titles",
                        "pipeline.review_draft_title_layout", title_layout.TASK_MD, title_layout.PROPOSALS,
                        "正式V2：先按正式标题规则审核语义分行与重点词，再做贴片预检和编码。")
        for rid in ids:
            action["prepareCommand"]["argv"].extend(["--record-id", rid])
        return action
    rows, plans, _ = stickers.plans_for(batch_id, record_ids=ids)
    try:
        stickers.load(batch_id, rows, plans)
    except (OSError, KeyError, ValueError, RuntimeError):
        action = _agent(batch_id, "planning_review_draft_stickers", "formal_v2_draft_stickers",
                        "pipeline.review_draft_sticker", stickers.TASK_MD, stickers.PROPOSALS,
                        "正式V2：按现有草稿规则逐条审核十帧与真实ASS，选择字幕上方安全贴片位置。")
        for rid in ids:
            action["prepareCommand"]["argv"].extend(["--record-id", rid])
        cmd = [sys.executable, '-m', 'pipeline.formal_v2', 'segment', '--job', batch_id]
        action['segmentRequest'] = str(state_path(manifest).with_name('segment-request.json'))
        action['segmentDryRunCommand'] = {'argv': cmd + ['--dry-run']}
        action['segmentApplyCommand'] = {'argv': cmd, 'background': True}
        return action
    return _command(batch_id, "rendering_review_drafts", "formal_v2_render_drafts",
                    [sys.executable, "-m", "pipeline.formal_v2", "render", "--job", batch_id],
                    "正式V2：串行生成720P草稿并上传飞书；全部上传回读完成后等待人工审核。", background=True)


def main():
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="正式V2测试版：人工审核前自动生成并上传草稿")
    parser.add_argument("action", choices=["prepare", "render", "segment"])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--job", required=True)
    args = parser.parse_args()
    if args.dry_run and args.action != 'segment':
        parser.error('--dry-run only for segment')
    result = segment(args.job, args.dry_run) if args.action == 'segment' else (prepare(args.job) if args.action == 'prepare' else render(args.job))
    print(f"正式V2草稿阶段：{result['phase']}，通过{len(result.get('passedRecordIds', []))}条")


if __name__ == "__main__":
    main()
