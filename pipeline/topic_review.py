"""Blind opening judgment followed by independent body review and one bounded repair."""
from __future__ import annotations

import argparse
import copy
import json
import time

from .core.job import job_dir, read_manifest, update_manifest
from .core.utils import is_punct, ms_to_clock, read_json, write_json
from .ip_profiles import profile_from_manifest
from .isolated_agent import IsolatedAgentError, fingerprint, input_bytes, run_task
from .isolated_topics import AUDIT_JSON, INSTRUCTIONS as PRODUCER_INSTRUCTIONS, enabled, source_rows
from .topic_agent import CANDIDATES_JSON, source_fingerprint, validate_topic_payload

REPORT_JSON = "topic-review-report.json"
INTERACTIONS = ("comments", "saves", "shares", "follows")
DIMENSIONS = ("audience", "opening", "sustained", "payoff", *INTERACTIONS, "accountFit", "commercialValue")
LEVELS = {"strong", "medium", "weak", "unknown"}
OPENING_INSTRUCTIONS = """你只审核观众最初会听到的真实开头，不能看到后文，也不能猜后文能兑现什么。
判断具体谁会停下、他们以为什么问题即将被回答、为什么愿意继续。冲突句式本身不等于吸引力。
无标题、封面、声音或画面信息时，只判断提供的口播入口，不猜整体点击率和播放量。
返回JSON：{"level":"strong|medium|weak|unknown","reason":"具体说明谁会看或划走及原因",
"perceivedTopic":"观众以为要讲什么","expectedValue":"观众期待得到什么",
"evidence":[{"index":提供的U编号,"quote":"开头原文中的连续引语"}]}。
strong表示人群关系和继续理由都直接显露；medium表示特定相关人群有清楚的继续理由；
weak表示看不出与自己有关或继续的回报；unknown表示提供的开头不足以判断。不要发明上下文。"""
INSTRUCTIONS = """你是没有参加选题的独立审核者。材料只有实际原话、账号和待播放开头，没有选题者自评。
先仅依据opening判断谁会停下、为何继续；后文精彩不能反过来证明开头有效。再检查body能否独立讲清
一个意思，以及context是否显示被省略的关键条件、否定或转折。完整故事、独立分点和相邻分点组合
都可能完整，不要求讲完原论述所有分点；承诺三个原因只讲一个则须修复。判断内容侧传播潜力，
不预测播放量，不把争议自动当成有价值，也不要求同时具备评论/收藏/转发。不要核验观点客观真伪。
openingAssessment 是另一个只看开头的会话已经作出的判断，必须原样保留在opening维度，不能用后文抬高。
分别判断评论(表态/经历)、收藏(将来使用)、转发(帮助他人/表达自己)、关注(期待持续供给)，不能合成分享总分，
也不要求每项都强。commercialValue只分析潜在客户、能力展示和后续承接；产品目标未知要明确未知，不猜收入。
只返回JSON：{"complete":true/false,"faithful":true/false,"needsHuman":true/false,
"completenessReason":"独立说明当前范围怎样讲清对象、展开和收束，省略内容是否改变原意",
"summary":"简短理由","evidence":[{"index":全局U编号,"quote":"原文连续引语"}],
"dimensions":{"audience":{"level":"strong|medium|weak|unknown","reason":"具体受众和为什么关心",
"evidence":[{"index":U编号,"quote":"原文"}]},"opening":同样结构,"sustained":同样结构,
"payoff":同样结构,"comments":同样结构,"saves":同样结构,"shares":同样结构,
"follows":同样结构,"accountFit":同样结构,"commercialValue":同样结构},
"repairable":true/false,"repairInstruction":"若现有原文中调整边界或高光能修复，写明确动作"}。
每个非unknown维度至少给一处body原文证据；unknown必须解释缺什么，不猜测。不得给总分。
没有足够上下文判断原意或关键指代时needsHuman=true。无法仅靠现有连续原话修复就repairable=false。
不要修改、重写或补造原话。"""
RULES_FP = fingerprint({"instructions": INSTRUCTIONS, "openingInstructions": OPENING_INSTRUCTIONS,
                        "gate": "complete-faithful-core-medium-v2"})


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
    if not str(result.get("completenessReason") or "").strip():
        raise IsolatedAgentError("审核缺少独立的完整性意见")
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


def validate_opening(result: dict, material: dict) -> None:
    if (result.get("level") not in LEVELS
            or any(not str(result.get(key) or "").strip()
                   for key in ("reason", "perceivedTopic", "expectedValue"))):
        raise IsolatedAgentError("独立开头判断缺少人群、主题或继续观看理由")
    _evidence(result.get("evidence"), {row["index"]: row for row in material["opening"]},
              required=result["level"] != "unknown")


def blind_material(candidate: dict, utterances: list) -> dict:
    start, end = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
    hook = candidate.get("hook")
    if hook:
        opening = source_rows(utterances, hook["startUtteranceIndex"], hook["endUtteranceIndex"])
    else:
        opening = []
        cutoff = utterances[start]["start_time"] + 5000
        for row in source_rows(utterances, start, end):
            if row["startTime"] >= cutoff:
                break
            if row["endTime"] <= cutoff:
                opening.append(row)
                continue
            # A long ASR utterance is not equivalent to the first five seconds.
            # Map timed spoken characters to an exact prefix of the source text.
            words = utterances[row["index"]].get("words") or []
            count = sum(sum(not is_punct(c) for c in str(word.get("text") or ""))
                        for word in words if word["end_time"] <= cutoff)
            if count:
                visible, spoken = [], 0
                for char in row["text"]:
                    if not is_punct(char):
                        if spoken >= count:
                            break
                        spoken += 1
                    visible.append(char)
                opening.append({**row, "text": "".join(visible), "endTime": cutoff})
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
        material = blind_material(effective, rows)
        validate_opening(item.get("openingAssessment") or {}, material)
        result = item.get("review") or {}
        if (result.get("dimensions") or {}).get("opening") != item["openingAssessment"]:
            raise IsolatedAgentError("全文审核改写了只看开头时的判断")
        verdict = validate_result(result, material)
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
    from .review_presentation import ROW_FIELDS, presentation
    report = load_report(batch_id)
    directory = job_dir(batch_id)
    approved = {item["topicIndex"]: item for item in report["approvedCandidates"]}
    decisions = {item["topicIndex"]: item for item in report["items"]}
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
        display = presentation(decisions[row["index"]], report, utterances)
        if any(row.get(key) != display[key] for key in ROW_FIELDS):
            raise IsolatedAgentError("飞书待推送审核意见与报告版本不一致")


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

    def assess(candidate, *, prefix=""):
        material = blind_material(candidate, utterances)
        opening_input = {key: material[key] for key in ("topicIndex", "account", "opening")}
        opening = call(f"{prefix}open-{candidate['topicIndex']:04d}", OPENING_INSTRUCTIONS, opening_input)
        validate_opening(opening["result"], opening_input)
        material["openingAssessment"] = opening["result"]
        full = call(f"{prefix}review-{candidate['topicIndex']:04d}", INSTRUCTIONS, material)
        result = copy.deepcopy(full["result"])
        if not isinstance(result.get("dimensions"), dict):
            raise IsolatedAgentError("全文审核缺少各维度意见")
        result["dimensions"]["opening"] = opening["result"]
        if opening["result"]["level"] in {"weak", "unknown"}:
            for name in INTERACTIONS:
                result["dimensions"][name] = {"level": "unknown",
                    "reason": "当前开头尚未提供继续理由，后文互动效果不作正向预测", "evidence": []}
        return material, result, opening["result"], [opening["sessionId"], full["sessionId"]]

    for candidate in candidates:
        index = candidate["topicIndex"]
        print(f"[独立审核] D{index}，共 {len(candidates)} 条，每条新会话", flush=True)
        material, result, opening, sessions = assess(candidate)
        initial_review = copy.deepcopy(result)
        decision = validate_result(result, material)
        effective = candidate
        repair_history = []
        if decision == "repair":
            start = max(0, candidate["startUtteranceIndex"] - 12)
            end = min(len(utterances) - 1, candidate["endUtteranceIndex"] + 12)
            repair_material = {"accounts": candidate["account"], "fixedTags": profile["fixedTagsByAccount"],
                "repairInstruction": result["repairInstruction"],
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
                repair_history.append({"instruction": result["repairInstruction"],
                    "beforeRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                    "afterRange": [effective["startUtteranceIndex"], effective["endUtteranceIndex"]]})
                material, result, opening, re_sessions = assess(effective, prefix="re")
                sessions += [fix["sessionId"], *re_sessions]
                decision = validate_result(result, material)
            if decision == "repair":
                decision = "needs_human"
        decisions.append({"topicIndex": index, "decision": decision, "sessionIds": sessions,
                          "effectiveCandidate": effective, "review": result,
                          "openingAssessment": opening, "initialReview": initial_review,
                          "repairHistory": repair_history})
        if decision == "pass":
            approved.append(effective)
    # Keep original stable D indices while checking duplicate boundaries across the approved set.
    if approved:
        validated = validate_topic_payload({"batchId": batch_id,
            "sourceFingerprint": source_fingerprint(utterances),
            "proposals": [{**c, "topicIndex": i} for i, c in enumerate(approved, 1)]},
            utterances, batch_id=batch_id, fingerprint=source_fingerprint(utterances), profile=profile)
        approved = [{**c, "topicIndex": original["topicIndex"]} for c, original in zip(validated, approved)]
    report = {"version": 2, "batchId": batch_id, "reviewedAt": int(time.time() * 1000),
        "sourceFingerprint": source_fingerprint(utterances),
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
