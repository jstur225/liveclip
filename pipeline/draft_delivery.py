"""Resume one record at a time, retaining verified V2 segment attachments."""
import argparse
import os
import time
from threading import RLock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import draft_editor as editor, formal_v2 as fv, review_draft as d
from . import review_draft_sticker as st, review_draft_title_layout as titles
from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json, run_cmd
from .isolated_agent import fingerprint

# Only the two rendering modules changed between the saved V2 baseline and V3.
# An old visual input may supply frames/title text, never approval for a new render.
V2_RENDERER = {"rendererSha256": "a46d49cac7064437aae38328632b723987f090e5cce152eaaf8137d8eb0dda4d",
               "renderContractsSha256": "248b1145c8ec18bb6644e12c03f3f9e354c42e5a33a54f46850f8d4f83a3f622"}


def prepare(batch_id, state, manifest, *, migrate=False):
    ids = state["passedRecordIds"]
    rows, review = d.inventory(batch_id, record_ids=ids)
    root = job_dir(batch_id)
    source = read_json(root / "semantic-source.json")["result"]["utterances"]
    plans = d.compile_cleaned_plans(batch_id, rows, source, manifest, require_title_layout=False)
    identity = d.source_identity(batch_id)
    if migrate:
        task = read_json(root / st.TASK)
        old = task["sourceIdentity"]
        if old not in (identity, {**identity, **V2_RENDERER}):
            raise d.ReviewDraftError("原片、语义来源或渲染依赖已变化，不能迁移旧抽帧")
        plans = titles.apply_to_plans(batch_id, plans, manifest, source=old)
    else:
        if manifest["orchestration"].get("workflowVersion") != "v3-fast":
            raise d.ReviewDraftError("旧批次须显式指定迁移")
        plans = editor.layout_titles(batch_id, plans, manifest)
        if not (root / st.TASK).exists():
            st.prepare_plans(batch_id, rows, plans, source, manifest, root)
        task = read_json(root / st.TASK)
        if task["sourceIdentity"] != identity:
            raise d.ReviewDraftError("草稿输入已变化，请刷新抽帧")
    if (task["batchId"] != batch_id or task["recordIds"] != ids
            or state["reviewFingerprint"] != review
            or task["taskFingerprint"] != fingerprint({k:v for k,v in task.items() if k != "taskFingerprint"})
            or task["inputFingerprint"] != fingerprint(rows)
            or task["renderLayoutPlanFingerprint"] != fingerprint(plans)
            or [p["recordId"] for p in plans] != ids or [x["recordId"] for x in task["items"]] != ids):
        raise d.ReviewDraftError("待交付行、选题、标题或画面任务与本轮输入不一致")
    return rows, plans, task, identity


def with_sticker(directory, manifest, plan, item):
    if (item["index"] != plan["index"] or item["recordId"] != plan["recordId"]
            or item["asset"] != st.t._task_asset(plan["account"], manifest)):
        raise d.ReviewDraftError("贴片素材或记录不匹配")
    sticker = editor.choose(directory, item)
    return {**plan, "teacherSticker": sticker, "reviewDraft": {**plan["reviewDraft"], "stickerRequired": True},
            "subtitles": {**plan["subtitles"], "positionBand": sticker["subtitleBand"],
                          "marginV": sticker["subtitleMarginV"]}}


def encode(batch_id, plan, manifest, work, *, preview=False):
    work.mkdir(parents=True, exist_ok=True)
    video = manifest["sourcePath"]
    output = work / ("preview" if preview else "out")
    plan_path = work / "draft-plan.json"
    write_json(plan_path, [plan])
    saved = work / "render-receipt.json"
    if not preview and saved.exists():
        receipt = read_json(saved)
        if receipt["plan"] != fingerprint(plan) or d.probe(Path(receipt["videoFile"])) != receipt["media"]:
            raise d.ReviewDraftError("已生成媒体或计划变化")
        return receipt
    cmd = [str(d.NODE_EXE), str(d.ROOT / "scripts/newcut.mjs"), "render", "--video", video,
           "--transcript", str(job_dir(batch_id) / "semantic-source.json"), "--plan", str(plan_path),
           "--output", str(output), "--review-draft", "720p"]
    if preview:
        cmd.extend(["--plan-only", "true"])
    env = {**os.environ, "FFMPEG_BIN":str(d.FFPROBE_BIN.with_name("ffmpeg.exe")), "FFPROBE_BIN":str(d.FFPROBE_BIN)}
    run_cmd(cmd, cwd=d.ROOT, log_file=work / "render.log", timeout=10800, env=env)
    result = read_json(output / "edit-plans.json")[0]
    if not Path(result["subtitleFile"]).is_file():
        raise d.ReviewDraftError("缺少实际字幕文件")
    if preview:
        return
    media = d.probe(Path(result["videoFile"]))
    if abs(media["durationSeconds"] - result["editPlan"]["outputDurationMs"]/1000) > .25:
        raise d.ReviewDraftError("音视频时长与计划不符")
    receipt = {"index":plan["index"], "recordId":plan["recordId"], "videoFile":result["videoFile"],
               "media":media, "plan":fingerprint(plan), "humanSubtitlesApproved":False,
               "notice":plan["teacherSticker"]["notice"]}
    write_json(saved, receipt)
    return receipt


def tokens(record):
    return {x["file_token"] for x in record["fields"].get(d.POLICY["attachmentField"]) or []}


def recover(folder, ids, records, binding, *, problems=None):
    verified = {}
    paths = list(folder.glob("segment-*.json")) + [folder / "editor-progress.json"]
    for path in paths:
        if not path.exists() or path.name == "segment-request.json":
            continue
        report = read_json(path)
        if path.name == "editor-progress.json" and report.get("binding") != binding:
            raise d.ReviewDraftError("交付断点输入变化")
        if report.get("batchId") != binding["batchId"] or report.get("humanSubtitlesApproved") is not False:
            raise d.ReviewDraftError("交付断点批次错误")
        for row in report.get("outputs", []):
            rid = row["recordId"]
            if rid in ids and row.get("fileToken") in tokens(records[rid]):
                try:
                    if d.probe(Path(row["videoFile"])) != row["media"]:
                        raise d.ReviewDraftError("已挂载草稿媒体指纹变化")
                    verified[rid] = row
                except (OSError, RuntimeError, ValueError) as exc:
                    if problems is None:
                        raise
                    problems[rid] = str(exc)[:250]
    return verified


def deliver(batch_id, *, migrate=False, preview=False, queue_root=None):
    from .workflow import workflow_lock
    from .paused_editor import scope
    manifest = read_manifest(batch_id)
    run_id = manifest["orchestration"]["runId"]
    directory = job_dir(batch_id)
    with workflow_lock(batch_id, lock_name=fv.LOCK, recover_stale=False), d.draft_lock(batch_id):
        fv._check_run(batch_id, run_id)
        state = fv.load_state(manifest)
        if state and state["phase"] == "uploaded":
            fv.require_uploaded(manifest)
            return state
        if not state or state["phase"] != "ready" or not state["passedRecordIds"]:
            raise d.ReviewDraftError("本轮未完成字幕和时长检查")
        selection = scope(manifest, state)
        ids = selection["ids"] if selection else state["passedRecordIds"]
        def save_selection():
            if selection:
                state.update(durationPassedRecordIds=state["passedRecordIds"],
                             pausedEditor=selection, passedRecordIds=ids)
        if not ids:
            if not preview:
                save_selection()
                fv._save(manifest, state)
            return state
        # Reuse a pre-pause task at its original scope, including its validated
        # frame and row fingerprints. Fresh tasks only extract selected frames.
        cached = selection and (directory / st.TASK).exists()
        original = cached and read_json(directory / st.TASK)["recordIds"] == state["passedRecordIds"]
        inputs = state if original or not selection else dict(state, passedRecordIds=ids)
        rows, plans, task, identity = prepare(batch_id, inputs, manifest, migrate=migrate)
        if original:
            subset = [(r,p,i) for r,p,i in zip(rows,plans,task["items"]) if r["recordId"] in ids]
            rows, plans, items = map(list, zip(*subset))
            task = dict(task, items=items)
        folder = fv.state_path(manifest).parent
        binding = {"batchId":batch_id, "state":state["fingerprint"], "task":task["taskFingerprint"],
                   "source":identity,"policy":editor.POLICY}
        records = {x["record_id"]:x for x in d.fetch_records(batch_id)}
        problems = {}
        done = recover(folder, ids, records, binding, problems=problems)
        if selection and any(done.get(rid, {}).get("fileToken") != token
                             for rid, token in selection["preserved"].items()):
            raise d.ReviewDraftError("暂停前已回读的附件变化，保留现场，不重新制作")
        mutex = RLock()
        report = {"batchId":batch_id, "binding":binding, "policy":editor.delivery_policy(),
                  "humanSubtitlesApproved":False,
                  "complete":False, "reviewFingerprint":state["reviewFingerprint"], "sourceIdentity":identity,
                  "inputFingerprint":fingerprint(rows), "outputs":[], "errors":problems,
                  "subtitleCleanupFingerprints":{p["recordId"]:p["reviewDraft"]["wholeSentenceCleanup"]["entryFingerprint"] for p in plans}}
        def guard():
            fv._check_run(batch_id, run_id)
            if (d.source_identity(batch_id) != identity or fv.load_state(read_manifest(batch_id)) != state
                    or scope(manifest, state) != selection):
                raise d.ReviewDraftError("批次或渲染输入变化，停止写入")
        def checkpoint():
            report["outputs"] = [done[rid] for rid in ids if rid in done]
            if not preview:
                write_json(folder/"editor-progress.json", report)
        def upload(row, entry, work):
            guard()
            base, table, _ = d.f._target(batch_id)
            path = f"/bitable/v1/apps/{base}/tables/{table}/records/{row['recordId']}"
            before = d.read_record(batch_id, path)
            if d.view(before) != row:
                raise d.ReviewDraftError("人工已修改记录，跳过旧稿")
            receipt = work / "upload-state.json"
            if tokens(before) and (not receipt.exists() or read_json(receipt).get("fileToken") not in tokens(before)):
                raise d.ReviewDraftError("发现其他附件，保留并待核对")
            token = d.upload_media(Path(entry["videoFile"]), base, receipt)
            guard()
            d.attach(batch_id, row, token, d.POLICY["attachmentField"], work / "attachment-state.json")
            if entry["notice"]:
                old = d.f._text_field(before["fields"].get("AI审核意见"))
                note = "草稿画面提示：" + entry["notice"]
                if note not in old:
                    after = d.read_record(batch_id, path)
                    if d.f._text_field(after["fields"].get("AI审核意见")) != old or d.view(after) != row:
                        raise d.ReviewDraftError("审核意见已更新，未覆盖")
                    guard()
                    d.f._api("PUT",path,{"fields":{"AI审核意见":(old+"\n"+note).strip()}})
                    if note not in d.f._text_field(d.read_record(batch_id,path)["fields"].get("AI审核意见")):
                        raise d.ReviewDraftError("提醒未回读")
            return {**entry,"fileToken":token,"replacedFileTokens":[]}
        def failed(rid, exc):
            with mutex:
                report["errors"][rid] = type(exc).__name__ + ": " + str(exc)[:250]
                print("暂停单条", rid, type(exc).__name__, flush=True)
                checkpoint()
        def publish(row, entry, work):
            rid = row["recordId"]
            try:
                result = upload(row, entry, work)
            except Exception as exc:
                failed(rid, exc)
                return
            with mutex:
                done[rid] = {**result, "verifiedAt":time.time()}
                checkpoint()
                print(batch_id, "回读完成",len(done),"/",len(ids), flush=True)
        waiting = [(r,p,i) for r,p,i in zip(rows,plans,task["items"])
                   if r["recordId"] not in done and r["recordId"] not in problems]
        pending = None
        with ThreadPoolExecutor(1) as uploader, ThreadPoolExecutor(1) as visuals:
            def layout(pos):
                guard()
                _, raw, item = waiting[pos]
                return with_sticker(directory, manifest, raw, item)
            upcoming = visuals.submit(layout, 0) if waiting else None
            for pos, (row, _, _) in enumerate(waiting):
                rid = row["recordId"]
                guard()
                current = upcoming
                if pos + 1 < len(waiting):
                    upcoming = visuals.submit(layout, pos + 1)
                try:
                    plan = current.result()
                    work = directory/"review-drafts"/f"D{plan['index']}-{fingerprint([identity,plan,row])[:20]}"
                    if preview:
                        encode(batch_id, plan, manifest, work, preview=True)
                        print(batch_id, "预检", plan["index"], flush=True)
                        continue
                    with d.serial_draft_lock(batch_id, queue_root=queue_root):
                        guard()
                        entry = encode(batch_id, plan, manifest, work)
                except Exception as exc:
                    if preview:
                        print(str(exc)[:400],flush=True)
                    failed(rid, exc)
                    continue
                if pending:
                    pending.result()
                pending = uploader.submit(publish, row, entry, work)
            if pending:
                pending.result()
        checkpoint()
        if report["errors"] or preview:
            return report
        guard()
        remote = {x["record_id"]:x for x in d.fetch_records(batch_id)}
        if set(done) != set(ids) or any(done[r]["fileToken"] not in tokens(remote[r]) for r in ids):
            raise d.ReviewDraftError("本轮附件未全部回读")
        report["complete"] = True
        save_selection()
        write_json(directory / d.REPORT, report)
        state.update(phase="uploaded", uploadedOutputs=report["outputs"],
                     draftReportFingerprint=fingerprint(report),humanSubtitlesApproved=False)
        fv._save(manifest, state)
        return state


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True)
    parser.add_argument("--migrate-v2", action="store_true")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    result = deliver(args.job, migrate=args.migrate_v2, preview=not args.publish)
    if result.get("errors"):
        raise SystemExit("部分技术异常已记录，其他记录继续保留")
