"""One candidate per blind reviewer session, one bounded repair, immutable audit."""
from __future__ import annotations

import argparse
import json

from .core.job import job_dir, read_manifest, update_manifest
from .core.utils import ms_to_clock, read_json, write_json
from .ip_profiles import profile_from_manifest
from .isolated_agent import IsolatedAgentError, fingerprint, input_bytes, run_task
from .isolated_topics import AUDIT_JSON, INSTRUCTIONS as PRODUCER_INSTRUCTIONS, enabled, source_rows
from .topic_agent import CANDIDATES_JSON, source_fingerprint, validate_topic_payload

REPORT_JSON = "topic-review-report.json"
DIMENSIONS = ("audience", "opening", "sustained", "payoff", "sharing", "accountFit")
LEVELS = {"strong", "medium", "weak", "unknown"}
INSTRUCTIONS = """你是没有参加选题的独立审核者。材料只有实际原话、账号和待播放开头，没有选题者自评。
先仅依据opening判断谁会停下、为何继续；后文精彩不能反过来证明开头有效。再检查body能否独立讲清
一个意思，以及context是否显示被省略的关键条件、否定或转折。完整故事、独立分点和相邻分点组合
都可能完整，不要求讲完原论述所有分点；承诺三个原因只讲一个则须修复。判断内容侧传播潜力，
不预测播放量，不把争议自动当成有价值，也不要求同时具备评论/收藏/转发。不要核验观点客观真伪。
只返回JSON：{"complete":true/false,"faithful":true/false,"needsHuman":true/false,
"summary":"简短理由","evidence":[{"index":全局U编号,"quote":"原文连续引语"}],
"dimensions":{"audience":{"level":"strong|medium|weak|unknown","reason":"具体受众和为什么关心",
"evidence":[{"index":U编号,"quote":"原文"}]},"opening":同样结构,"sustained":同样结构,
"payoff":同样结构,"sharing":同样结构,"accountFit":同样结构},
"repairable":true/false,"repairInstruction":"若现有原文中调整边界或高光能修复，写明确动作"}。
每个非unknown维度至少给一处body原文证据；unknown必须解释缺什么，不猜测。不得给总分。
没有足够上下文判断原意或关键指代时needsHuman=true。无法仅靠现有连续原话修复就repairable=false。
不要修改、重写或补造原话。"""
RULES_FP = fingerprint({"instructions": INSTRUCTIONS, "gate": "complete-faithful-core-medium-v1"})


def _evidence(items, rows: dict, *, required=True):
    if not isinstance(items, list) or (required and not items):
        raise IsolatedAgentError("审核结论缺少原文证据")
    for evidence in items:
        if (not isinstance(evidence, dict) or type(evidence.get("index")) is not int
                or evidence["index"] not in rows or not isinstance(evidence.get("quote"), str)
                or not evidence["quote"].strip()
                or evidence["quote"] not in rows[evidence["index"]]["text"]):
            raise IsolatedAgentError("审核证据不是提供的原文连续引语")


def validate_result(result: dict, material: dict) -> str:
    for field in ("complete", "faithful", "needsHuman", "repairable"):
        if type(result.get(field)) is not bool:
            raise IsolatedAgentError(f"审核结果缺少布尔字段 {field}")
    if not str(result.get("summary") or "").strip():
        raise IsolatedAgentError("审核缺少结论理由")
    body = {row["index"]: row for row in material["body"]}
    available = {**body, **{row["index"]: row for row in material["context"]}}
    _evidence(result.get("evidence"), available)
    dimensions = result.get("dimensions") or {}
    for name in DIMENSIONS:
        item = dimensions.get(name) or {}
        if item.get("level") not in LEVELS or not str(item.get("reason") or "").strip():
            raise IsolatedAgentError(f"审核维度 {name} 不完整")
        _evidence(item.get("evidence"), body, required=item["level"] != "unknown")
    if result["needsHuman"]:
        return "needs_human"
    core = ("audience", "opening", "sustained", "payoff", "accountFit")
    if any(dimensions[name]["level"] == "unknown" for name in core):
        return "needs_human"
    passed = (result["complete"] and result["faithful"]
              and all(dimensions[name]["level"] in {"strong", "medium"} for name in core))
    if passed:
        return "pass"
    if result["repairable"]:
        if not str(result.get("repairInstruction") or "").strip():
            raise IsolatedAgentError("可修复结论缺少具体修复动作")
        return "repair"
    return "reject"


def blind_material(candidate: dict, utterances: list) -> dict:
    start, end = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
    hook = candidate.get("hook")
    opening = (source_rows(utterances, hook["startUtteranceIndex"], hook["endUtteranceIndex"])
               if hook else [row for row in source_rows(utterances, start, end)
                             if row["startTime"] < utterances[start]["start_time"] + 5000])
    return {"topicIndex": candidate["topicIndex"], "account": candidate["account"],
            "opening": opening, "body": source_rows(utterances, start, end),
            "context": source_rows(utterances, max(0, start - 3), start - 1)
                       + source_rows(utterances, end + 1, min(len(utterances) - 1, end + 3))}


def _inputs(batch_id: str):
    manifest = read_manifest(batch_id)
    if not enabled(manifest):
        raise IsolatedAgentError("批次未启用独立选题流程")
    directory = job_dir(batch_id)
    rows = read_json(directory / "semantic-source.json")["result"]["utterances"]
    payload = read_json(directory / CANDIDATES_JSON)
    audit = read_json(directory / AUDIT_JSON)
    candidates = payload.get("candidates") or []
    if (payload.get("sourceFingerprint") != source_fingerprint(rows)
            or audit.get("sourceFingerprint") != payload["sourceFingerprint"]
            or audit.get("candidatesFingerprint") != fingerprint(candidates)
            or not audit.get("generationSessionIds")):
        raise IsolatedAgentError("生成审计、候选或原文指纹不匹配，不能独立审核")
    return manifest, directory, rows, candidates, audit


def load_report(batch_id: str) -> dict:
    _, directory, rows, candidates, audit = _inputs(batch_id)
    report = read_json(directory / REPORT_JSON)
    if (report.get("sourceFingerprint") != source_fingerprint(rows)
            or report.get("candidatesFingerprint") != fingerprint(candidates)
            or report.get("generationAuditFingerprint") != fingerprint(audit)
            or report.get("rulesFingerprint") != RULES_FP
            or report.get("approvedFingerprint") != fingerprint(report.get("approvedCandidates"))
            or len(report.get("items") or []) != len(candidates)):
        raise IsolatedAgentError("审核报告过期或缺项，不能进入标题与生产")
    by_index = {item["topicIndex"]: item for item in candidates}
    decisions = report["items"]
    if ({item.get("topicIndex") for item in decisions} != set(by_index)
            or len(decisions) != len(by_index)):
        raise IsolatedAgentError("审核报告的选题编号缺失或重复")
    sessions = set(audit["generationSessionIds"])
    passed = []
    for item in decisions:
        ids = item.get("sessionIds") or []
        if not ids or any(not isinstance(s, str) or not s or s in sessions for s in ids):
            raise IsolatedAgentError("审核收据存在会话复用")
        if len(ids) != len(set(ids)):
            raise IsolatedAgentError("审核与修复复用了会话")
        sessions.update(ids)
        effective = item.get("effectiveCandidate") or {}
        if effective.get("topicIndex") != item["topicIndex"]:
            raise IsolatedAgentError("审核结论与实际候选编号不一致")
        verdict = validate_result(item.get("review") or {}, blind_material(effective, rows))
        expected = "needs_human" if verdict == "repair" else verdict
        if item.get("decision") != expected:
            raise IsolatedAgentError("审核决定不符合已记录的证据与规则")
        if expected == "pass":
            passed.append(effective)
    if fingerprint(passed) != report["approvedFingerprint"]:
        raise IsolatedAgentError("审核通过集合与逐条决定不一致")
    return report


def locked_highlight(candidate: dict, utterances: list) -> str:
    from .topics_local import NO_HIGHLIGHT_MARKER
    hook = candidate.get("hook")
    if not hook:
        return NO_HIGHLIGHT_MARKER
    return "\n".join(f"[{ms_to_clock(row['start_time'], with_ms=False)}] {row['text']}"
                     for row in utterances[hook["startUtteranceIndex"]:hook["endUtteranceIndex"] + 1])


def require_plan_review(batch_id: str) -> None:
    report = load_report(batch_id)
    directory = job_dir(batch_id)
    approved = {item["topicIndex"]: item for item in report["approvedCandidates"]}
    plan = read_json(directory / "semantic-plan.json")
    rows = read_json(directory / "feishu-rows.json")["rows"]
    utterances = read_json(directory / "semantic-source.json")["result"]["utterances"]
    if (not approved or len(plan) != len(approved) or len(rows) != len(approved)
            or {item["index"] for item in plan} != set(approved)
            or {item["index"] for item in rows} != set(approved)):
        raise IsolatedAgentError("生产集合不等于独立审核通过集合")
    for item in plan:
        candidate = approved[item["index"]]
        if any(item.get(key) != candidate.get(key) for key in (
                "startUtteranceIndex", "endUtteranceIndex", "hook", "account")):
            raise IsolatedAgentError("审核后切片、账号或播放开头发生变化，不能使用旧审核")
    for row in rows:
        candidate = approved[row["index"]]
        expected_body = "\n".join(
            f"[{ms_to_clock(u['start_time'], with_ms=False)}] {u['text']}"
            for u in utterances[candidate["startUtteranceIndex"]:candidate["endUtteranceIndex"] + 1])
        if (row.get("status") != "选中" or row.get("content") != expected_body
                or row.get("highlightContent") != locked_highlight(candidate, utterances)):
            raise IsolatedAgentError("飞书待推送内容或开头与审核版本不一致")


def run(batch_id: str, *, execute=run_task) -> dict:
    manifest, directory, utterances, candidates, audit = _inputs(batch_id)
    if manifest.get("stage") != "topic_candidates":
        raise IsolatedAgentError("独立审核要求 stage=topic_candidates")
    producer_sessions = set(audit["generationSessionIds"])
    used_sessions = set(producer_sessions)
    decisions, approved = [], []
    profile = profile_from_manifest(manifest)

    def call(task_id, instructions, material):
        receipt = execute(directory, task_id, instructions, material)
        if not receipt.get("sessionId") or receipt["sessionId"] in used_sessions:
            raise IsolatedAgentError("生成者与审核者或不同任务复用了会话，拒绝自审")
        used_sessions.add(receipt["sessionId"])
        return receipt

    for candidate in candidates:
        index = candidate["topicIndex"]
        print(f"[独立审核] D{index}，共 {len(candidates)} 条，每条新会话", flush=True)
        material = blind_material(candidate, utterances)
        receipt = call(f"review-{index:04d}", INSTRUCTIONS, material)
        decision = validate_result(receipt["result"], material)
        sessions = [receipt["sessionId"]]
        effective = candidate
        if decision == "repair":
            start = max(0, candidate["startUtteranceIndex"] - 12)
            end = min(len(utterances) - 1, candidate["endUtteranceIndex"] + 12)
            repair_material = {"accounts": candidate["account"], "fixedTags": profile["fixedTagsByAccount"],
                "repairInstruction": receipt["result"]["repairInstruction"],
                "previousRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                "source": source_rows(utterances, start, end)}
            repair_prompt = PRODUCER_INSTRUCTIONS + "\n本轮只修复指定范围的问题，只返回一个候选；不能换成无关选题。"
            # An oversized repair becomes an exception, never a silently truncated task.
            if input_bytes(repair_prompt, repair_material) <= 24000:
                fix = call(f"repair-{index:04d}", repair_prompt, repair_material)
                proposals = fix["result"].get("proposals")
                if not isinstance(proposals, list) or len(proposals) != 1:
                    raise IsolatedAgentError("修复必须只返回一个候选")
                proposed = {**proposals[0], "topicIndex": 1}
                if not start <= proposed["startUtteranceIndex"] <= proposed["endUtteranceIndex"] <= end:
                    raise IsolatedAgentError("修复越过提供的原文")
                if (proposed["endUtteranceIndex"] < candidate["startUtteranceIndex"]
                        or proposed["startUtteranceIndex"] > candidate["endUtteranceIndex"]):
                    raise IsolatedAgentError("修复换成了无关范围")
                checked = validate_topic_payload({"batchId": batch_id,
                    "sourceFingerprint": source_fingerprint(utterances), "proposals": [proposed]},
                    utterances, batch_id=batch_id, fingerprint=source_fingerprint(utterances), profile=profile)[0]
                effective = {**checked, "topicIndex": index}
                material = blind_material(effective, utterances)
                receipt = call(f"rereview-{index:04d}", INSTRUCTIONS, material)
                sessions += [fix["sessionId"], receipt["sessionId"]]
                decision = validate_result(receipt["result"], material)
            if decision == "repair":
                decision = "needs_human"
        decisions.append({"topicIndex": index, "decision": decision, "sessionIds": sessions,
                          "effectiveCandidate": effective, "review": receipt["result"]})
        if decision == "pass":
            approved.append(effective)
    # Keep original stable D indices while checking duplicate boundaries across the approved set.
    if approved:
        validated = validate_topic_payload({"batchId": batch_id,
            "sourceFingerprint": source_fingerprint(utterances),
            "proposals": [{**c, "topicIndex": i} for i, c in enumerate(approved, 1)]},
            utterances, batch_id=batch_id, fingerprint=source_fingerprint(utterances), profile=profile)
        approved = [{**c, "topicIndex": original["topicIndex"]} for c, original in zip(validated, approved)]
    report = {"version": 1, "batchId": batch_id, "sourceFingerprint": source_fingerprint(utterances),
        "candidatesFingerprint": fingerprint(candidates), "generationAuditFingerprint": fingerprint(audit),
        "rulesFingerprint": RULES_FP, "approvedCandidates": approved,
        "approvedFingerprint": fingerprint(approved), "items": decisions,
        "counts": {name: sum(item["decision"] == name for item in decisions)
                   for name in ("pass", "reject", "needs_human")}}
    write_json(directory / REPORT_JSON, report)
    update_manifest(batch_id, artifacts={"topicReview": REPORT_JSON, "topicReviewCounts": report["counts"]})
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run", choices=["run"])
    parser.add_argument("--job", required=True)
    args = parser.parse_args()
    report = run(args.job)
    print(json.dumps(report["counts"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
