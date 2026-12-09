"""Semantic, whole-sentence cleanup exclusively for the experimental draft sidecar.

An Agent reviews every original sentence. The compiler can only keep or remove
whole original rows; it never substitutes text or infers removals from keywords.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from . import review_draft as d
from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json, atomic_write, ms_to_clock
from .isolated_agent import fingerprint

FIELD = "草稿字幕"
POLICY = "draft-whole-sentence-cleanup-v1"
TASK = "review-draft-subtitle-task.json"
TASK_MD = "review-draft-subtitle-task.md"
PROPOSALS = "review-draft-subtitle-proposals.json"
PLAN = "review-draft-subtitle-plan.json"
CATEGORIES = {"pure_filler", "duplicate", "name_call", "chat_interaction", "live_order_prompt"}


def source_identity(batch_id):
    # Sentence decisions bind to speech and source media. Visual-only rule/code
    # updates invalidate render/preflight identities, not paid semantic receipts.
    identity = d.source_identity(batch_id)
    return {k: identity[k] for k in ("semanticSha256", "video", "videoSize", "videoMtimeNs")
            if k in identity}


def input_row(row):
    return {k: v for k, v in row.items() if k != "draftContent"}


def matches_input(item, row):
    """Human acceptance can change selection state, never the bound subtitle input."""
    allowed = {"待选", "选中", "剪辑通过"}
    if row.get("status") not in allowed:
        return False
    return any(fingerprint({**input_row(row), "status": status}) == item["rowFingerprint"] for status in allowed)


def sentence_rows(row, source, manifest):
    aligned, _, _ = d.align_ai_body(row, source, manifest)
    return [{"utteranceIndex": x["utteranceIndex"], "startMs": x["startMs"], "endMs": x["endMs"],
             "text": x["approvedText"]} for x in aligned]


def prepare(batch_id, review_dir=None, record_ids=None, *, review_feedback=None):
    if review_feedback is not None and (not isinstance(review_feedback, str) or not review_feedback.strip()):
        raise d.ReviewDraftError("定向复核反馈必须是非空UTF-8文本")
    rows, review_fp = d.inventory(batch_id, review_dir, record_ids)
    if not rows:
        raise d.ReviewDraftError("本轮没有可清理的AI通过项")
    directory = job_dir(batch_id)
    source = read_json(directory / "semantic-source.json")["result"]["utterances"]
    identity = source_identity(batch_id)
    items = []
    for row in rows:
        item = {"index": row["index"], "recordId": row["recordId"], "title": row["title"],
                "rowFingerprint": fingerprint(input_row(row)), "beforeDraftContent": row.get("draftContent", ""),
                "sentences": sentence_rows(row, source, read_manifest(batch_id))}
        item["evidenceFingerprint"] = fingerprint({"batchId": batch_id, "sourceIdentity": identity, **item})
        items.append(item)
    task = {"version": 1, "policyVersion": POLICY, "batchId": batch_id, "sourceIdentity": identity,
            "reviewDir": str(review_dir) if review_dir else None, "reviewFingerprint": review_fp,
            "recordIds": [x["recordId"] for x in rows], "items": items}
    if review_feedback is not None:
        task["reviewFeedback"] = review_feedback.strip()
    task["taskFingerprint"] = fingerprint(task)
    write_json(directory / TASK, task)
    write_json(directory / PROPOSALS, {"version": 1, "policyVersion": POLICY, "batchId": batch_id,
        "taskFingerprint": task["taskFingerprint"], "items": []})
    lines = ["# 草稿旁路：独立子Agent整句去口水词审核", "", "真正的逐句删留判断必须由独立子Agent完成。总控只编排、校验、回填与编译，不得手工填写提案或自填成功收据。",
        "prepare后运行pipeline.review_draft_subtitles run（或pipeline.review_draft_subtitle_agent --job）；独立worker无工具、无历史、新进程和新会话。apply/load均核对原始执行收据和逐字结果。",
        "必须通读每条完整原文，逐句明确keep/remove，不能漏审、改字、重写或重排。",
        "仅删除：没有实质信息的纯口水句pure_filler；重复表达duplicate；直播点名name_call；公屏互动chat_interaction；催下单live_order_prompt。",
        "出现“然后、就是、嗯、啊”不构成删除理由；包含观点、事实、步骤、例子、限定条件或必要衔接的整句应保留。",
        "真实案例中的姓名、业务分析中的互动/成交/课程价值，不等于直播点名或催单；不要因为含相关词就删除。",
        "duplicate须指向同条最终保留的一句duplicateOfUtteranceIndex，说明没有新增信息；不能将两遍都删掉。",
        "删除后应保持指代、论证和结尾可理解，无法确认时保留；禁止设删减比例。不得把整条删空。",
        "每句提案格式：{utteranceIndex,decision:'keep'|'remove'}；remove另填category、reason，duplicate另填duplicateOfUtteranceIndex。",
        "输出items每项必须包含index、recordId、evidenceFingerprint、decisions；程序从原文生成草稿字幕，不接受替换文字。",
        "本步骤只写草稿字幕字段与本地审计，不改内容、标题、状态、人工字幕或主流程。删除句子的音画与字幕同步删除。",
        "apply --publish之后必须运行pipeline.review_draft_duration --job <id> --publish（沿用review-dir与record-id范围），回填AI审核结论/意见；正文不足60秒时同时将状态设为AI弃选，不进入贴片预检或编码。", ""]
    lines += ["时长检查回填并确认通过后，直接进入贴片十帧预检和720P串行编码。草稿旁路不运行二次识别、不要求二识报告、不回填或清空ai字幕疑点；正式字幕流程的二次识别保持原样。", ""]
    if review_feedback is not None:
        lines += ["## 本轮定向复核反馈", task["reviewFeedback"], "由独立子Agent按原规则重新判断，总控不得手改删留决定。", ""]
    for item in items:
        lines += [f"## D{item['index']} {item['title']}", f"recordId={item['recordId']}；evidenceFingerprint={item['evidenceFingerprint']}", ""]
        lines += [f"- U{x['utteranceIndex']:04d} [{ms_to_clock(x['startMs'], with_ms=False)}] {x['text']}" for x in item["sentences"]]
        lines.append("")
    atomic_write(directory / TASK_MD, "\n".join(lines))
    return task


def compile_decisions(item, raw):
    if (raw.get("recordId") != item["recordId"] or raw.get("index") != item["index"]
            or raw.get("evidenceFingerprint") != item["evidenceFingerprint"]):
        raise d.ReviewDraftError("草稿删句审核来自其他记录或已过期")
    if set(raw) != {"index", "recordId", "evidenceFingerprint", "decisions"}:
        raise d.ReviewDraftError("草稿清理提案只接受整句决定，禁止提交替换文本或未知字段")
    rows = {x["utteranceIndex"]: x for x in item["sentences"]}
    decisions = raw.get("decisions")
    if not isinstance(decisions, list):
        raise d.ReviewDraftError("缺少逐句草稿审核决定")
    by_index = {}
    for decision in decisions:
        u = decision.get("utteranceIndex")
        if type(u) is not int or u not in rows or u in by_index:
            raise d.ReviewDraftError("草稿删句包含重复、越界或无效U编号")
        action = decision.get("decision")
        if action not in {"keep", "remove"}:
            raise d.ReviewDraftError("每句必须明确keep或remove")
        allowed = {"utteranceIndex", "decision"}
        if action == "remove":
            allowed |= {"category", "reason"}
            if decision.get("category") not in CATEGORIES or len(str(decision.get("reason") or "").strip()) < 4:
                raise d.ReviewDraftError("删除整句须有明确类型与语义理由")
            if decision["category"] == "duplicate":
                allowed.add("duplicateOfUtteranceIndex")
        if set(decision) != allowed:
            raise d.ReviewDraftError("只允许整句保留或删除；不接受改写、局部删字或缺失依据")
        by_index[u] = decision
    if set(by_index) != set(rows):
        raise d.ReviewDraftError("草稿审核漏句，必须覆盖全部原句")
    kept = [x["utteranceIndex"] for x in item["sentences"] if by_index[x["utteranceIndex"]]["decision"] == "keep"]
    if not kept:
        raise d.ReviewDraftError("草稿清理后无正文，不能生成空视频；需重新评估本条选题")
    for u, decision in by_index.items():
        if decision.get("category") == "duplicate":
            ref = decision.get("duplicateOfUtteranceIndex")
            if type(ref) is not int or ref == u or ref not in kept:
                raise d.ReviewDraftError("重复句必须指向同条最终保留的一句，不能两遍都删除")
    removed = [{**rows[u], **by_index[u]} for u in rows if u not in kept]
    text = "\n".join(f"[{ms_to_clock(x['startMs'], with_ms=False)}] {x['text']}" for x in item["sentences"] if x["utteranceIndex"] in kept)
    return {"keptUtteranceIndexes": kept, "removedSentences": removed, "draftContent": text}


def current_task(batch_id):
    """Validate live inputs before either paid child execution or applying it."""
    directory = job_dir(batch_id)
    task = read_json(directory / TASK)
    body = {k: v for k, v in task.items() if k != "taskFingerprint"}
    if (task.get("batchId") != batch_id or task.get("policyVersion") != POLICY
            or fingerprint(body) != task.get("taskFingerprint") or task["sourceIdentity"] != source_identity(batch_id)):
        raise d.ReviewDraftError("草稿清理任务或源素材已变，须重新prepare")
    rows, review_fp = d.inventory(batch_id, task["reviewDir"], task["recordIds"])
    by_id = {r["recordId"]: r for r in rows}
    if review_fp != task["reviewFingerprint"]:
        raise d.ReviewDraftError("选题审核结果已变化，须重新prepare草稿清理")
    if len(task["items"]) != len(by_id) or set(by_id) != {x["recordId"] for x in task["items"]}:
        raise d.ReviewDraftError("草稿任务记录集合不完整")
    source = read_json(directory / "semantic-source.json")["result"]["utterances"]
    manifest = read_manifest(batch_id)
    for item in task["items"]:
        row = by_id[item["recordId"]]
        if item["rowFingerprint"] != fingerprint(input_row(row)):
            raise d.ReviewDraftError("草稿原文或记录已变化，拒绝旧删句任务")
        if (item["index"] != row["index"] or item["title"] != row["title"]
                or item["sentences"] != sentence_rows(row, source, manifest)):
            raise d.ReviewDraftError("草稿任务中的原句、时间轴或记录身份不对应当前原文")
        expected_evidence = fingerprint({"batchId": batch_id, "sourceIdentity": task["sourceIdentity"],
            **{k: v for k, v in item.items() if k != "evidenceFingerprint"}})
        if item["evidenceFingerprint"] != expected_evidence:
            raise d.ReviewDraftError("草稿原句审核证据指纹不一致")
    return task, rows


def apply(batch_id, *, publish=False, publication_guard=None):
    directory = job_dir(batch_id)
    task, rows = current_task(batch_id)
    by_id = {r["recordId"]: r for r in rows}
    proposal = read_json(directory / PROPOSALS)
    if (proposal.get("version") != 1 or proposal.get("policyVersion") != POLICY
            or proposal.get("batchId") != batch_id or proposal.get("taskFingerprint") != task["taskFingerprint"]):
        raise d.ReviewDraftError("草稿清理提案没有绑定本轮任务")
    raw_items = proposal.get("items", [])
    raw_by_id = {x["recordId"]: x for x in raw_items}
    if len(raw_by_id) != len(raw_items) or set(raw_by_id) != set(by_id):
        raise d.ReviewDraftError("草稿清理提案漏项、重复或包含其他记录")
    from .review_draft_subtitle_agent import validate_proposal
    execution_fp = validate_proposal(directory, task, proposal)
    entries = []
    for item in task["items"]:
        row = by_id[item["recordId"]]
        if item["rowFingerprint"] != fingerprint(input_row(row)):
            raise d.ReviewDraftError("草稿原文或记录已变化，拒绝应用旧删句决定")
        entry = {**item, **compile_decisions(item, raw_by_id[item["recordId"]]),
            "decisions": raw_by_id[item["recordId"]]["decisions"], "policyVersion": POLICY,
            "sourceIdentity": task["sourceIdentity"], "taskFingerprint": task["taskFingerprint"],
            "agentExecutionFingerprint": execution_fp}
        entry["entryFingerprint"] = fingerprint(entry)
        entries.append(entry)
    previous = read_json(directory / PLAN).get("items", []) if (directory / PLAN).exists() else []
    merged = {x["recordId"]: x for x in previous}
    merged.update({x["recordId"]: x for x in entries})
    write_json(directory / PLAN, {"version": 1, "batchId": batch_id, "policyVersion": POLICY, "items": list(merged.values())})
    if publish:
        publish_entries(batch_id, rows, entries, publication_guard=publication_guard)
    return {"records": len(entries), "removedSentences": sum(len(x["removedSentences"]) for x in entries), "published": publish}


def publish_entries(batch_id, rows, entries, *, publication_guard=None):
    base, table, _ = d.f._target(batch_id)
    schema = list(d.f._selection_fields(base, table))
    if not any(x["field_name"] == FIELD and x["type"] == 1 for x in schema):
        raise d.ReviewDraftError("请先在目标表新增文本字段“草稿字幕”；不写入原内容字段")
    by_id = {r["recordId"]: r for r in rows}
    for entry in entries:
        if publication_guard:
            publication_guard()
        rid = entry["recordId"]
        path = f"/bitable/v1/apps/{base}/tables/{table}/records/{rid}"
        before = d.view(d.f._api("GET", path)["record"])
        if fingerprint(input_row(before)) != entry["rowFingerprint"] or source_identity(batch_id) != entry["sourceIdentity"]:
            raise d.ReviewDraftError("发布草稿字幕前原文或素材已变化")
        state_path = job_dir(batch_id) / "review-draft-subtitle-publish" / f"{rid}-{entry['entryFingerprint'][:20]}.json"
        state = read_json(state_path) if state_path.exists() else {}
        if before.get("draftContent", "") != entry["draftContent"]:
            if before.get("draftContent", "") != entry["beforeDraftContent"]:
                raise d.ReviewDraftError("草稿字幕已被其他人修改，保留现值，不覆盖")
            if state.get("attempted"):
                raise d.ReviewDraftError("草稿字幕上次写入结果未知，须核对，禁止盲目重写")
            if publication_guard:
                publication_guard()
            write_json(state_path, {"attempted": True, "recordId": rid, "entryFingerprint": entry["entryFingerprint"]})
            d.f._api("PUT", path, {"fields": {FIELD: entry["draftContent"]}})
        after = d.view(d.f._api("GET", path)["record"])
        if after.get("draftContent") != entry["draftContent"] or input_row(after) != input_row(before):
            raise d.ReviewDraftError("草稿字幕回读不一致，保留审计并停止")
        write_json(state_path, {"attempted": True, "confirmed": True, "recordId": rid, "entryFingerprint": entry["entryFingerprint"]})


def load(batch_id, rows, source):
    path = job_dir(batch_id) / PLAN
    if not path.exists():
        raise d.ReviewDraftError("草稿须先完成整句清理并回填草稿字幕：运行pipeline.review_draft_subtitles prepare/apply --publish")
    plan = read_json(path)
    if plan.get("batchId") != batch_id or plan.get("policyVersion") != POLICY:
        raise d.ReviewDraftError("草稿清理版本或批次不匹配")
    entries = {x["recordId"]: x for x in plan["items"]}
    identity = source_identity(batch_id)
    result = {}
    for row in rows:
        item = entries.get(row["recordId"])
        if not item or fingerprint({k: v for k, v in item.items() if k != "entryFingerprint"}) != item.get("entryFingerprint"):
            raise d.ReviewDraftError("草稿清理结果缺失或被修改")
        from .review_draft_subtitle_agent import validate_entry
        validate_entry(job_dir(batch_id), item)
        if item["sourceIdentity"] != identity or not matches_input(item, row):
            raise d.ReviewDraftError("原文或素材已变，草稿字幕需要重新审核")
        if item["sentences"] != sentence_rows(row, source, read_manifest(batch_id)):
            raise d.ReviewDraftError("草稿清理原句或时间轴已变")
        compiled = compile_decisions(item, {k: item[k] for k in ["index", "recordId", "evidenceFingerprint", "decisions"]})
        if any(item[k] != compiled[k] for k in compiled):
            raise d.ReviewDraftError("草稿清理结果与逐句决定不一致")
        if not row.get("draftContent") or row["draftContent"] != item["draftContent"]:
            raise d.ReviewDraftError("草稿字幕未回填或已修改；保留原值，复核后再渲染")
        result[row["recordId"]] = item
    return result


def main():
    parser = argparse.ArgumentParser(description="仅草稿旁路：逐句审核去口水词，不修改正式字幕")
    parser.add_argument("action", choices=["prepare", "run", "apply"])
    parser.add_argument("--job", required=True)
    parser.add_argument("--review-dir", type=Path)
    parser.add_argument("--record-id", action="append")
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--review-feedback-file", type=Path, help="仅prepare：UTF-8定向复核反馈，不修改全局审核规则")
    args = parser.parse_args()
    if args.review_feedback_file is not None and args.action != "prepare":
        parser.error("--review-feedback-file仅用于prepare，反馈写入新任务后再run/apply")
    if args.action == "prepare":
        review_feedback = args.review_feedback_file.read_text(encoding="utf-8-sig") if args.review_feedback_file else None
        result = prepare(args.job, args.review_dir, args.record_id, review_feedback=review_feedback)
        print(f"草稿整句清理任务已准备：{len(result['items'])}条；必须交独立子Agent run")
    elif args.action == "run":
        if args.publish:
            raise d.ReviewDraftError("run只执行独立子Agent；回填请另行apply --publish")
        from .review_draft_subtitle_agent import run
        result = run(args.job)
        print(f"草稿清理独立子Agent完成：{len(result['executions'])}个新进程收据，待apply校验")
    else:
        result = apply(args.job, publish=args.publish)
        print(f"草稿整句清理apply完成：{result['records']}条")


if __name__ == "__main__":
    main()
