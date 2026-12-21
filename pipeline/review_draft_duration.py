"""Deterministic 60-second body gate for the explicit draft sidecar."""
from __future__ import annotations

import argparse
from pathlib import Path

from . import review_draft as d, review_draft_subtitles as c
from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json
from .isolated_agent import fingerprint

POLICY = "draft-body-minimum-60s-v1"
MIN_BODY_MS = 60_000
REPORT = "review-draft-duration-report.json"
STATES = "review-draft-duration-publish"
VERDICT, OPINION = "AI审核结论", "AI审核意见"
STATUS = "状态"


def _resume_row(row, state):
    """Undo only this publication's exact values for frozen-input validation."""
    row = dict(row)
    if state and state.get("attempted"):
        for key, field in (("aiReviewVerdict", VERDICT), ("status", STATUS)):
            if field in state["expectedFields"] and row[key] == state["expectedFields"][field]:
                row[key] = state["beforeRow"][key]
    return row


def assess(plan, source):
    # The same explicit-cut timeline drives actual draft audio/video. Hooks do not count.
    body_ms = sum(x["outputEndMs"] - x["outputStartMs"]
                  for x in d.draft_timeline(plan, source) if x["kind"] == "body")
    passed = body_ms >= MIN_BODY_MS
    return {"policyVersion": POLICY, "bodyDurationMs": body_ms, "minimumBodyMs": MIN_BODY_MS,
            "decision": "pass" if passed else "reject",
            "reason": f"去口水后有效正文{body_ms / 1000:.3f}秒，"
                      + ("达到60秒，草稿时长检查通过。" if passed else "不足60秒，淘汰；停止贴片预检、渲染和上传。")
                      + "不计前置高光、片头片尾；按整句删减后的实际音画时间轴计算。"}


def _state_path(batch_id, entry_fp, rid):
    return job_dir(batch_id) / STATES / f"{rid}-{entry_fp}.json"


def _save(path, state):
    state["stateFingerprint"] = fingerprint({k: v for k, v in state.items() if k != "stateFingerprint"})
    write_json(path, state)


def _read(path):
    if not path.exists():
        return None
    state = read_json(path)
    if fingerprint({k: v for k, v in state.items() if k != "stateFingerprint"}) != state.get("stateFingerprint"):
        raise d.ReviewDraftError("草稿时长检查发布凭证已变更")
    return state


def require_passed(batch_id, plans, source):
    """Called before any sticker frame extraction or draft render/cache reuse."""
    for plan in plans:
        result = assess(plan, source)
        if result["decision"] != "pass":
            raise d.ReviewDraftError(f"D{plan['index']}草稿时长不通过：{result['reason']}")
        entry_fp = plan["reviewDraft"]["wholeSentenceCleanup"]["entryFingerprint"]
        state = _read(_state_path(batch_id, entry_fp, plan["recordId"]))
        if (not state or not state.get("confirmed") or state.get("assessment") != result
                or state.get("batchId") != batch_id or state.get("recordId") != plan["recordId"]
                or state.get("entryFingerprint") != entry_fp
                or state.get("expectedFields", {}).get(VERDICT) not in {"通过", "修复后通过"}):
            raise d.ReviewDraftError("草稿时长检查未回填确认；先运行pipeline.review_draft_duration --job <id> --publish")


def _publish(batch_id, row, entry, result, schema, *, publication_guard=None):
    base, table, _ = d.f._target(batch_id)
    rid = row["recordId"]
    path = f"/bitable/v1/apps/{base}/tables/{table}/records/{rid}"
    state_path = _state_path(batch_id, entry["entryFingerprint"], rid)
    state = _read(state_path)
    # Search and single-record GET serialize rich text, numbers and formulas
    # differently. Compare the original fields from the same endpoint throughout.
    before = d.batch_record(batch_id, rid)
    fields = before["fields"]
    current = _resume_row(d.view(before), state)
    if (current != row or fingerprint(c.input_row(current)) != entry["rowFingerprint"]
            or fields.get(c.FIELD) is None or d.f._text_field(fields.get(c.FIELD)) != entry["draftContent"]
            or c.source_identity(batch_id) != entry["sourceIdentity"]):
        raise d.ReviewDraftError("回填时长审核前原文、草稿字幕、状态或素材已变化")
    if state is None:
        old_opinion = d.f._text_field(fields.get(OPINION))
        note = f"【草稿时长复检｜{entry['entryFingerprint'][:12]}】\n{result['reason']}"
        state = {"batchId": batch_id, "recordId": rid, "entryFingerprint": entry["entryFingerprint"],
                 "assessment": result, "beforeRow": row,
                 "beforeFields": {k: d.f._text_field(fields.get(k)) for k in
                                  ((VERDICT, OPINION, STATUS) if result["decision"] == "reject" else (VERDICT, OPINION))},
                 "expectedFields": {VERDICT: "淘汰" if result["decision"] == "reject" else row["aiReviewVerdict"],
                                    OPINION: (old_opinion + "\n\n" if old_opinion else "") + note,
                                    **({STATUS: "AI弃选"} if result["decision"] == "reject" else {})},
                 "attempted": False, "confirmed": False}
    if result["decision"] == "reject" and STATUS not in state["expectedFields"]:
        # Preserve old two-field receipts, then publish the missing rejection status.
        actual_old = {k: d.f._text_field(fields.get(k)) for k in (VERDICT, OPINION)}
        if state.get("attempted") and actual_old != state["expectedFields"]:
            raise d.ReviewDraftError("旧时长审核写入结果未知或已被修改，禁止补写状态")
        state = {**state, "previousPublication": dict(state),
                 "beforeFields": {**actual_old, STATUS: fields.get(STATUS)},
                 "expectedFields": {**state["expectedFields"], STATUS: "AI弃选"},
                 "attempted": False, "confirmed": False}
    if (state["assessment"] != result or state["entryFingerprint"] != entry["entryFingerprint"]
            or state["beforeRow"] != row):
        raise d.ReviewDraftError("时长审核任务与已有发布凭证不一致")
    by_name = {x["field_name"]: x for x in schema}
    if (by_name.get(VERDICT, {}).get("type") != 3 or by_name.get(OPINION, {}).get("type") != 1
            or state["expectedFields"][VERDICT] not in
            {x["name"] for x in (by_name.get(VERDICT, {}).get("property") or {}).get("options", [])}):
        raise d.ReviewDraftError("AI审核结论须为现有单选选项、AI审核意见须为文本；不自动修改字段")
    if STATUS in state["expectedFields"]:
        status_schema = by_name.get(STATUS, {})
        if (status_schema.get("type") != 3 or "AI弃选" not in
                {x["name"] for x in (status_schema.get("property") or {}).get("options", [])}):
            raise d.ReviewDraftError("状态须为包含AI弃选的单选字段；不自动修改字段")
    actual = {k: d.f._text_field(fields.get(k)) for k in state["expectedFields"]}
    if actual != state["expectedFields"]:
        if state.get("attempted"):
            raise d.ReviewDraftError("时长审核上次写入结果未知或已被修改，保留现值，禁止盲目重写")
        if actual != state["beforeFields"]:
            raise d.ReviewDraftError("AI审核结论或意见已被其他人修改，保留现值")
        if publication_guard:
            publication_guard()
        state["attempted"] = True
        _save(state_path, state)
        d.f._api("PUT", path, {"fields": state["expectedFields"]})
    after = d.batch_record(batch_id, rid)["fields"]
    system = {x["field_name"] for x in schema if x["type"] in {1002, 1004}}
    if (any(d.f._text_field(after.get(k)) != v for k, v in state["expectedFields"].items())
            or any(fields.get(k) != after.get(k) for k in set(fields) | set(after)
                   if k not in set(state["expectedFields"]) | system)):
        raise d.ReviewDraftError("时长审核回读不一致或其他字段变化；保留现场并停止")
    state["confirmed"] = True
    _save(state_path, state)
    return state


def run(batch_id, review_dir=None, record_ids=None, *, publish=False, publication_guard=None):
    directory = job_dir(batch_id)
    entries = {x["recordId"]: x for x in read_json(directory / c.PLAN)["items"]}
    passed, review_fp = d.review_passes(batch_id, review_dir)
    records = d.fetch_records(batch_id)
    selected = []
    for rec in records:
        row = d.view(rec)
        rid = row["recordId"]
        if record_ids and rid not in record_ids:
            continue
        if rid not in entries:
            if record_ids:
                raise d.ReviewDraftError("指定记录没有独立子Agent清理结果")
            continue
        state = _read(_state_path(batch_id, entries[rid]["entryFingerprint"], rid))
        # Only the exact rejection written by this gate can be resumed. Other rejects stay rejected.
        row = _resume_row(row, state)
        if row["index"] not in passed or row["aiReviewVerdict"] not in {"通过", "修复后通过"} or row["status"] not in {"待选", "选中", "剪辑通过"}:
            if record_ids:
                raise d.ReviewDraftError("指定记录须有冻结正文通过结论且未被人工弃选")
            continue
        if passed[row["index"]] is not None:
            expected = "\n".join(f"[{d.ms_to_clock(x['startTime'], with_ms=False)}] {x['text']}" for x in passed[row["index"]])
            if row["content"] != expected:
                raise d.ReviewDraftError("原正文已偏离冻结终审，停止时长检查")
        selected.append(row)
    selected.sort(key=lambda r: (r["index"], r["recordId"]))
    if not selected or (record_ids and {r["recordId"] for r in selected} != set(record_ids)):
        raise d.ReviewDraftError("没有完整匹配本轮时长检查范围")
    source = read_json(directory / "semantic-source.json")["result"]["utterances"]
    cleaned = c.load(batch_id, selected, source)
    manifest = read_manifest(batch_id)
    base, table, _ = d.f._target(batch_id)
    schema = list(d.f._selection_fields(base, table)) if publish else []
    results = []
    for row in selected:
        if publication_guard:
            publication_guard()
        entry = cleaned[row["recordId"]]
        plan = d.compile_plan(row, source, manifest, kept_utterance_indexes=entry["keptUtteranceIndexes"],
                              cleanup_fingerprint=entry["entryFingerprint"])
        result = assess(plan, source)
        if publish:
            _publish(batch_id, row, entry, result, schema, publication_guard=publication_guard)
        results.append({"recordId": row["recordId"], "index": row["index"],
                        "entryFingerprint": entry["entryFingerprint"], **result, "published": publish})
    previous = read_json(directory / REPORT).get("items", []) if (directory / REPORT).exists() else []
    merged = {x["recordId"]: x for x in previous}
    merged.update({x["recordId"]: x for x in results})
    report = {"batchId": batch_id, "policyVersion": POLICY, "reviewFingerprint": review_fp, "items": list(merged.values())}
    write_json(directory / REPORT, report)
    return {"records": len(results), "passed": sum(x["decision"] == "pass" for x in results),
            "rejected": sum(x["decision"] == "reject" for x in results), "published": publish, "items": results}


def main():
    parser = argparse.ArgumentParser(description="草稿60秒正文门槛；回填AI审核结论和意见，淘汰时设为AI弃选")
    parser.add_argument("--job", required=True)
    parser.add_argument("--review-dir", type=Path)
    parser.add_argument("--record-id", action="append")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    result = run(args.job, args.review_dir, args.record_id, publish=args.publish)
    print(f"草稿时长复检：{result['records']}条，通过{result['passed']}条，淘汰{result['rejected']}条；回填={result['published']}")


if __name__ == "__main__":
    main()
