"""Blind opening judgment followed by independent body review and one bounded repair."""
from __future__ import annotations

import argparse
import copy
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor

from .core.job import job_dir, read_manifest, update_manifest
from .core.utils import is_punct, ms_to_clock, read_json, write_json
from .ip_profiles import profile_from_manifest
from .isolated_agent import IsolatedAgentError, fingerprint, input_bytes, run_task
from .isolated_topics import AUDIT_JSON, INSTRUCTIONS as PRODUCER_INSTRUCTIONS, enabled, source_rows
from .topic_agent import (CANDIDATES_JSON, LEGACY_MIN_DURATION_S, MIN_DURATION_S, TopicProposalError, source_fingerprint,
                          validate_topic_payload, _normalize_overlap_reason)
from .clip_hooks import HookError, highlight_text, hook_rows, normalize_hook
from .opening_search import INSTRUCTIONS as SEARCH_INSTRUCTIONS, select_hooks
from .post_review_dedup import finalize as finalize_overlaps, validate_audit as validate_overlap_audit
from .topic_rounds import current_round, require_current_round

REPORT_JSON = "topic-review-report.json"
INTERACTIONS = ("comments", "saves", "shares", "follows")
DIMENSIONS = ("audience", "opening", "sustained", "payoff", *INTERACTIONS, "accountFit", "commercialValue")
LEVELS = {"strong", "medium", "weak", "unknown"}
OPENING_INSTRUCTIONS = """你只审核观众最初会听到的真实开头，不能看到后文，也不能猜后文能兑现什么。
场景是已拍摄的直播切片，只能使用原开头或片内<=5秒原话高光，不允许改稿或补录。
相关目标观众在第一两句话中感到有关、好奇、有反差、情绪或用途之一，即可有继续理由；
不要求吸引所有人，不要求每句话都精彩，不要求五秒内交代完整结论。
分级按切片入口判断：能指出某类相关观众正在等待的具体比较、解释、后果或做法，即可为medium。
人物/产品名称尚未介绍、使用代词、方法尚未揭晓，均不能单独作为weak或unknown的理由；
只有缺失信息让问题或悬念本身都不可辨认，才构成指代缺陷。不得因大多数陌生人不懂专业对象而否定目标人群。
若reason已指出相关人群和具体继续理由，应据此判断medium或strong；判weak须说明该理由为何仍不足，
不能只重复“没说卖什么/没有具体名称/还没讲结论”。纯寒暄、纯代词且没有可辨认的问题或张力仍是weak。
openingObservation表示观察窗口，不是成片剪断位置。窗口末尾落在句中不能据此断言视频剪断、
内容不完整或需要扩长高光；只判断已经听见的入口有无吸引力。短高光之后会接回正文。
判断具体谁会停下、他们以为什么问题即将被回答、为什么愿意继续。冲突句式本身不等于吸引力。
无标题、封面、声音或画面信息时，只判断提供的口播入口，不猜整体点击率和播放量。
返回JSON：{"level":"strong|medium|weak|unknown","reason":"具体说明谁会看或划走及原因",
"perceivedTopic":"观众以为要讲什么","expectedValue":"观众期待得到什么",
"evidence":[{"index":提供的U编号,"quote":"开头原文中的连续引语"}]}。
strong表示人群关系和继续理由都直接显露；medium表示特定相关人群有清楚的继续理由；
weak表示看不出与自己有关或继续的回报；unknown表示提供的开头不足以判断。不要发明上下文。"""
INSTRUCTIONS = """你是没有参加选题的独立审核者。材料只有实际原话、账号和待播放开头，没有选题者自评。
这是已经拍完的直播切片，不能改稿、补录或添加过渡口播。正文须为连续原文；允许把正文内部
不超过5秒的原话高光前置后接回正文，这与连续正文要求兼容。开头较弱只建议片内换高光，
不要为修开头把完整正文缩成不足40秒；只有正文确实不完整、跑题或省略关键条件才建议调边界。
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
                        "openingSearch": SEARCH_INSTRUCTIONS, "gate": "source-only-story-first-v3"})
BODY_PAYOFF_INSTRUCTIONS = """
观看收获（payoff）单独根据当前正文判断。先在 reason 里用一句话写清观众实际能带走什么，
再在 evidence 中引用使这句话成立的正文原话。核对细节是否直接支持该收获，不能用旁边的故事、标题或后续预告补足。
具体观察、有辨识度且讲清的观点、故事、亲身经历、解释或办法均可成立。与观点有关的案例、实际行动、结果、
对照、适用对象或理由都能支撑展开。只要一个较小观点已经讲清，就按这个观点评价，不强求教程或大结论。
若主要内容只提出问题、预告后续、重复笼统断言，或具体细节和主张的关系没有讲清，指出缺了什么再判断收获等级。
标题是否忠实另作判断，标题的问题不能当作正文收获不足的证据。仅因这项取证要求，不建议改写或重切正文。
"""
BODY_PAYOFF_RULES_FP = fingerprint({"baseRules": RULES_FP, "bodyPayoffInstructions": BODY_PAYOFF_INSTRUCTIONS})
BODY_FIRST_INSTRUCTIONS = """你是直播切片的独立正文审核员，判断当前正文是否值得进入候选池。
标题、高光、账号与选题者的评价不参与判断。只用正文判断收获；前后文只用于核对指代、条件和原意。
正文能独立讲清一个意思且没有因截取改变原意，并有明确收获，就保留。具体观察、讲清的观点、故事、
亲身经历、解释或办法都可以成立。案例、实际行动、结果、对照、适用对象或理由均可支撑收获。
较小但已经讲清的观点也算，不强求教程或大结论。只有提问、预告、泛泛断言，或细节与观点没有可辨认的关联，
且没有独立讲清的较小内容时，收获不足。节奏慢、口语重复、直播互动或入口弱，不能单独决定去留。
只有断点、指代或跳转妨碍理解或改变原意，才判不完整或不忠实。不要核查事实、改稿、补录或重切正文。
只输出JSON：{"complete":true或false,"faithful":true或false,"hasPayoff":true或false,
"takeaway":"一句话说明观众能带走什么；若没有，写明实际说了什么",
"reason":"说明判定依据或缺失的关键内容","evidence":[{"index":正文U编号,"quote":"正文连续原话"}]}。"""
BODY_FIRST_RULES_FP = fingerprint({"baseRules": RULES_FP, "bodyFirstInstructions": BODY_FIRST_INSTRUCTIONS,
                                    "packaging": "locked-body-v1"})


def _rules_fingerprint(policy: dict) -> str:
    if policy.get("bodyFirstReview") is True:
        return BODY_FIRST_RULES_FP
    return BODY_PAYOFF_RULES_FP if policy.get("bodyPayoffEvidence") is True else RULES_FP


def _evidence(items, rows: dict, *, required=True):
    if not isinstance(items, list) or (required and not items):
        raise IsolatedAgentError("审核结论缺少原文证据")
    for evidence in items:
        if (not isinstance(evidence, dict) or type(evidence.get("index")) is not int
                or evidence["index"] not in rows or not isinstance(evidence.get("quote"), str)
                or not evidence["quote"].strip()
                or not any(evidence["quote"] in text for text in
                           rows[evidence["index"]].get("texts", [rows[evidence["index"]].get("text", "")]))):
            raise IsolatedAgentError("审核证据不是提供的原文连续引语")


def _body_verdict(result: dict, body: list) -> str:
    fields = ("complete", "faithful", "hasPayoff")
    if any(type(result.get(key)) is not bool for key in fields):
        raise IsolatedAgentError("正文审核缺少完整、忠实或收获结论")
    if any(not isinstance(result.get(key), str) or not result[key].strip() for key in ("takeaway", "reason")):
        raise IsolatedAgentError("正文审核缺少收获或理由")
    _evidence(result.get("evidence"), {row["index"]: row for row in body})
    return "pass" if all(result[key] for key in fields) else "reject"


def _body_presentation(result: dict, opening: dict) -> dict:
    dimensions = {key: {"level": "unknown", "reason": "本轮仅审核正文是否可独立保留", "evidence": []}
                  for key in DIMENSIONS}
    dimensions["opening"] = opening
    dimensions["payoff"] = {"level": "medium" if result["hasPayoff"] else "weak",
                            "reason": result["takeaway"], "evidence": result["evidence"]}
    return {"complete": result["complete"], "faithful": result["faithful"],
            "needsHuman": False, "repairable": False, "summary": result["reason"],
            "completenessReason": result["reason"], "evidence": result["evidence"], "dimensions": dimensions}


def validate_result(result: dict, material: dict, *, binary=False) -> str:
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
    if binary and (result["needsHuman"] or any(
            dimensions[name]["level"] == "unknown"
            for name in ("audience", "opening", "sustained", "payoff", "accountFit"))):
        return "repair" if result["repairable"] and result.get("repairInstruction") else "reject"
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
    rows = {}
    for row in material["opening"]:
        rows.setdefault(row["index"], {"texts": []})["texts"].append(row["text"])
    _evidence(result.get("evidence"), rows,
              required=result["level"] != "unknown")


def _opening_prefix(utterances: list, start: int, end: int, duration: int) -> list:
        opening = []
        cutoff = utterances[start]["start_time"] + duration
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
        return opening


def blind_material(candidate: dict, utterances: list) -> dict:
    start, end = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
    hook = candidate.get("hook")
    opening = []
    remaining = 5000
    if hook:
        opening = hook_rows(hook, utterances)
        remaining -= opening[-1]["endTime"] - opening[0]["startTime"]
    if remaining > 0:
        opening += _opening_prefix(utterances, start, end, remaining)
    return {"topicIndex": candidate["topicIndex"], "account": candidate["account"],
            **({"title": candidate["publishTitle"], "shortTitle": candidate["shortTitle"]}
               if candidate.get("publishTitle") else {}),
            "opening": opening,
            "openingObservation": {"windowMs": 5000, "playbackContinues": True,
                "windowEndIsNotClipEnd": True, "mode": "highlight_then_body" if hook else "body_opening"},
            "body": source_rows(utterances, start, end),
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
    require_current_round(manifest, payload, audit)
    candidates = payload.get("candidates") or []
    if (payload.get("sourceFingerprint") != source_fingerprint(rows)
            or audit.get("sourceFingerprint") != payload["sourceFingerprint"]
            or audit.get("candidatesFingerprint") != fingerprint(candidates)
            or not audit.get("generationSessionIds")):
        raise IsolatedAgentError("生成审计、候选或原文指纹不匹配，不能独立审核")
    return manifest, directory, rows, candidates, audit


def load_report(batch_id: str) -> dict:
    manifest, directory, rows, candidates, audit = _inputs(batch_id)
    rules_fp = _rules_fingerprint(manifest["isolatedTopics"])
    body_first = rules_fp == BODY_FIRST_RULES_FP
    report = read_json(directory / REPORT_JSON)
    require_current_round(manifest, report)
    if (report.get("sourceFingerprint") != source_fingerprint(rows)
            or report.get("candidatesFingerprint") != fingerprint(candidates)
            or report.get("generationAuditFingerprint") != fingerprint(audit)
            or report.get("rulesFingerprint") != rules_fp
            or report.get("approvedFingerprint") != fingerprint(report.get("approvedCandidates"))
            or len(report.get("items") or []) != len(candidates)):
        raise IsolatedAgentError("审核报告过期或缺项，不能进入标题与生产")
    by_index = {item["topicIndex"]: item for item in candidates}
    decisions = report["items"]
    if ({item.get("topicIndex") for item in decisions} != set(by_index)
            or len(decisions) != len(by_index)):
        raise IsolatedAgentError("审核报告的选题编号缺失或重复")
    validate_overlap_audit(report, rows)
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
        if effective.get("hook"):
            try:
                checked_hook = normalize_hook(effective["hook"], effective["startUtteranceIndex"],
                                              effective["endUtteranceIndex"], rows)
            except HookError as error:
                raise IsolatedAgentError(str(error)) from None
            if checked_hook != effective["hook"]:
                raise IsolatedAgentError("审核高光与原文字词时间轴不一致")
        for search in item.get("openingSearches") or []:
            if (search.get("bodyPreserved") is not True or search.get("bodyRange") !=
                    [effective["startUtteranceIndex"], effective["endUtteranceIndex"]]):
                raise IsolatedAgentError("高光重选改变了锁定的正文范围")
        material = blind_material(effective, rows)
        validate_opening(item.get("openingAssessment") or {}, material)
        result = item.get("review") or {}
        if (result.get("dimensions") or {}).get("opening") != item["openingAssessment"]:
            raise IsolatedAgentError("全文审核改写了只看开头时的判断")
        if body_first:
            original = by_index[item["topicIndex"]]
            if any(effective.get(key) != original.get(key) for key in (
                    "startUtteranceIndex", "endUtteranceIndex", "account")):
                raise IsolatedAgentError("正文优先审核不得改变正文范围或账号")
            body_review = item.get("bodyReview") or {}
            verdict = _body_verdict(body_review, material["body"])
            if result != _body_presentation(body_review, item["openingAssessment"]):
                raise IsolatedAgentError("展示结论与正文审核不一致")
            if verdict == "pass" and not item.get("deduplication"):
                title = effective.get("titleAudit") or {}
                if (not effective.get("publishTitle") or title.get("title") != effective["publishTitle"]
                        or not effective.get("shortTitle") or title.get("shortTitle") != effective["shortTitle"]
                        or effective.get("titleSessionId") not in ids):
                    raise IsolatedAgentError("缺少已审核的标题或标题会话")
        else:
            verdict = validate_result(result, material, binary=report.get("binaryDecisions", False))
        expected = ("reject" if report.get("binaryDecisions") else "needs_human") if verdict == "repair" else verdict
        if item.get("deduplication"):
            if verdict != "pass":
                raise IsolatedAgentError("去重淘汰应保留原有内容审核通过结论")
            expected = "reject"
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
    return highlight_text(hook, utterances)


def require_plan_review(batch_id: str) -> None:
    from .review_presentation import ROW_FIELDS, presentation
    from .isolated_topics import human_review_required
    expected_status = "待选" if human_review_required(read_manifest(batch_id)) else "选中"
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
        if (row.get("status") != expected_status or row.get("content") != expected_body
                or row.get("highlightContent") != locked_highlight(candidate, utterances)):
            raise IsolatedAgentError("飞书待推送内容或开头与审核版本不一致")
        display = presentation(decisions[row["index"]], report, utterances)
        if any(row.get(key) != display[key] for key in ROW_FIELDS):
            raise IsolatedAgentError("飞书待推送审核意见与报告版本不一致")


def run(batch_id: str, *, execute=run_task, prepare_candidate=None, binary=False, workers=1) -> dict:
    if workers not in (1, 2):
        raise IsolatedAgentError("审核并发只允许1或2")
    manifest, directory, utterances, candidates, audit = _inputs(batch_id)
    policy = manifest.get("isolatedTopics") or {}
    body_first = policy.get("bodyFirstReview") is True
    binary = body_first or binary or policy.get("binaryDecisions", False)
    body_payoff_evidence = policy.get("bodyPayoffEvidence") is True
    # Older generation audits predate the duration snapshot and used 40 seconds.
    min_duration_s = audit.get("minDurationSeconds", LEGACY_MIN_DURATION_S)
    full_instructions = INSTRUCTIONS.replace(f"{LEGACY_MIN_DURATION_S:g}秒", f"{min_duration_s:g}秒")
    full_instructions += BODY_PAYOFF_INSTRUCTIONS if body_payoff_evidence else ""
    search_enabled = policy.get("openingSearch", False)
    budget = int(policy.get("requestBytes", 24000))
    if execute is run_task:
        def execute(folder, task_id, prompt, material):
            try:
                return run_task(folder, task_id, prompt, material, max_input_bytes=budget)
            except IsolatedAgentError as error:
                if not body_first or "JSONDecodeError" not in str(error):
                    raise
                return run_task(folder, task_id + "-format2", prompt + "\n只返回一个有效的JSON对象。",
                                material, max_input_bytes=budget)
    if manifest.get("stage") != "topic_candidates":
        raise IsolatedAgentError("独立审核要求 stage=topic_candidates")
    producer_sessions = set(audit["generationSessionIds"])
    used_sessions = set(producer_sessions)
    decisions, approved = [], []
    profile = profile_from_manifest(manifest)
    session_lock = threading.Lock()

    active_round = current_round(manifest)

    def call(task_id, instructions, material):
        if active_round["number"] > 1:
            task_id = f"{task_id}-r{active_round['number']:04d}"
        receipt = execute(directory, task_id, instructions, material)
        with session_lock:
            if not receipt.get("sessionId") or receipt["sessionId"] in used_sessions:
                raise IsolatedAgentError("生成者与审核者或不同任务复用了会话，拒绝自审")
            used_sessions.add(receipt["sessionId"])
        return receipt

    def judge_opening(candidate, *, task_id):
        material = blind_material(candidate, utterances)
        fields = ("topicIndex", "account", "opening", "openingObservation")
        if not body_first:
            fields += ("title", "shortTitle")
        opening_input = {key: material[key] for key in fields if key in material}
        opening = call(task_id, OPENING_INSTRUCTIONS, opening_input)
        sessions = [opening["sessionId"]]
        try:
            validate_opening(opening["result"], opening_input)
        except IsolatedAgentError as error:
            if not binary:
                raise
            opening = call(task_id + "-schema2", OPENING_INSTRUCTIONS +
                "\n上次结果不符合JSON字段或原文证据要求；修正具体错误，不能看到后文或猜测。",
                {**opening_input, "previousResult": opening["result"], "validationError": str(error)})
            sessions.append(opening["sessionId"])
            validate_opening(opening["result"], opening_input)
        return opening, sessions

    def assess(candidate, *, prefix="", frozen_opening=None):
        material = blind_material(candidate, utterances)
        if frozen_opening is None:
            opening, sessions = judge_opening(candidate, task_id=f"{prefix}open-{candidate['topicIndex']:04d}")
        else:
            opening, sessions = frozen_opening, []
        material["openingAssessment"] = opening["result"]
        prompt = full_instructions + ("\n本轮最终只作要/不要。普通质量问题不要交给人工；无法证实独立完整或忠实即拒绝，能在现有原话修复则给一次具体修复动作。标题和短标题也是待审方案，必须忠实匹配实际正文，不得夸大或许诺正文未兑现的收获。" if binary else "")
        full = call(f"{prefix}review-{candidate['topicIndex']:04d}", prompt, material)
        sessions.append(full["sessionId"])
        def normalize(receipt):
            result = copy.deepcopy(receipt["result"])
            if not isinstance(result.get("dimensions"), dict):
                raise IsolatedAgentError("全文审核缺少各维度意见")
            result["dimensions"]["opening"] = opening["result"]
            if opening["result"]["level"] in {"weak", "unknown"}:
                for name in INTERACTIONS:
                    result["dimensions"][name] = {"level": "unknown",
                        "reason": "当前开头尚未提供继续理由，后文互动效果不作正向预测", "evidence": []}
            validate_result(result, material, binary=binary)
            return result
        try:
            result = normalize(full)
        except IsolatedAgentError as error:
            if not binary:
                raise
            full = call(f"{prefix}review-{candidate['topicIndex']:04d}-schema2", prompt +
                "\n上次结果字段或证据不合规。本次仅纠正明确错误，所有引语必须是对应U编号的连续原话。",
                {**material, "previousResult": full["result"], "validationError": str(error)})
            sessions.append(full["sessionId"])
            result = normalize(full)
        return material, result, opening["result"], sessions

    def body_is_sound(result):
        return (result["complete"] and result["faithful"] and not result["needsHuman"]
                and all(result["dimensions"][key]["level"] in {"medium", "strong"}
                        for key in ("audience", "sustained", "payoff", "accountFit")))

    def search_opening(candidate, result, opening, *, prefix, takeaway=None):
        hooks, search_audit, sessions = select_hooks(candidate, utterances, call, prefix=prefix,
                                                       budget=budget, takeaway=takeaway)
        variants = ([None] if candidate.get("hook") else []) + hooks
        best, best_opening, best_receipt = candidate, opening, None
        rank = {"unknown": 0, "weak": 1, "medium": 2, "strong": 3}
        evaluations = []
        for number, hook in enumerate(variants, 1):
            variant = {**candidate, "hook": hook}
            receipt, ids = judge_opening(variant,
                task_id=f"{prefix}option-{candidate['topicIndex']:04d}-{number:02d}")
            sessions += ids
            evaluations.append({"hook": hook, "assessment": receipt["result"], "sessionIds": ids})
            level = receipt["result"]["level"]
            if rank[level] > rank[best_opening["level"]] and (not body_first or level in {"medium", "strong"}):
                best, best_opening, best_receipt = variant, receipt["result"], receipt
        search_audit.update(originalHook=candidate.get("hook"), selectedHook=best.get("hook"),
                            evaluations=evaluations, bodyPreserved=True)
        if best_receipt is not None and not body_first:
            _, result, best_opening, ids = assess(best, prefix=prefix + "chosen-", frozen_opening=best_receipt)
            sessions += ids
        return best, result, best_opening, sessions, search_audit

    def evaluate_body(candidate):
        index = candidate["topicIndex"]
        material = blind_material(candidate, utterances)
        body_input = {key: material[key] for key in ("body", "context")}
        task = f"body-{index:04d}"
        receipt = call(task, BODY_FIRST_INSTRUCTIONS, body_input)
        sessions = [receipt["sessionId"]]
        try:
            decision = _body_verdict(receipt["result"], body_input["body"])
        except IsolatedAgentError as error:
            receipt = call(task + "-schema2", BODY_FIRST_INSTRUCTIONS + "\n只纠正输出格式或引用错误。",
                           {**body_input, "validationError": str(error)})
            sessions.append(receipt["sessionId"])
            decision = _body_verdict(receipt["result"], body_input["body"])
        body_review = receipt["result"]
        opening = {"level": "unknown", "reason": "正文未通过，未评估开头",
                   "perceivedTopic": "未评估", "expectedValue": "未评估", "evidence": []}
        return {"topicIndex": index, "decision": decision, "sessionIds": sessions,
                "effectiveCandidate": copy.deepcopy(candidate), "bodyReview": body_review,
                "review": _body_presentation(body_review, opening), "openingAssessment": opening,
                "repairHistory": [], "openingSearches": []}

    def package_body(item):
        if item["decision"] != "pass":
            return item
        candidate = item["effectiveCandidate"]
        takeaway = item["bodyReview"]["takeaway"]
        effective, sessions = prepare_review_title(batch_id, candidate, utterances, takeaway, call,
                                                   publish_lexicon=publish_lexicon)
        item["sessionIds"].extend(sessions)
        receipt, sessions = judge_opening(effective, task_id=f"open-{item['topicIndex']:04d}")
        item["sessionIds"].extend(sessions)
        opening = receipt["result"]
        item["initialReview"] = _body_presentation(item["bodyReview"], opening)
        if search_enabled and opening["level"] in {"weak", "unknown"}:
            current_hook = effective.get("hook")
            effective, _, opening, sessions, search = search_opening(
                effective, None, opening, prefix="pick-", takeaway=takeaway)
            item["sessionIds"].extend(sessions)
            item["openingSearches"].append(search)
            if effective.get("hook") != current_hook:
                item["repairHistory"].append({"kind": "opening_selection", "instruction": "改用片内原话开头",
                                              "beforeRange": search["bodyRange"], "afterRange": search["bodyRange"]})
        item.update(effectiveCandidate=effective, openingAssessment=opening,
                    review=_body_presentation(item["bodyReview"], opening))
        return item

    def evaluate(candidate):
        index = candidate["topicIndex"]
        if prepare_candidate:
            candidate = prepare_candidate(candidate, "", call)
        print(f"[独立审核] D{index}，共 {len(candidates)} 条，每条新会话", flush=True)
        material, result, opening, sessions = assess(candidate)
        if candidate.get("titleSessionId"):
            sessions.insert(0, candidate["titleSessionId"])
        initial_review = copy.deepcopy(result)
        decision = validate_result(result, material, binary=binary)
        effective = candidate
        repair_history = []
        opening_searches = []
        if search_enabled and body_is_sound(result) and opening["level"] in {"weak", "unknown"}:
            effective, result, opening, ids, search_audit = search_opening(candidate, result, opening, prefix="pick-")
            sessions += ids
            opening_searches.append(search_audit)
            repair_history.append({"kind": "opening_selection", "instruction": "保持完整正文，在片内重选不超过5秒的原话高光并独立复审",
                "beforeRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                "afterRange": [effective["startUtteranceIndex"], effective["endUtteranceIndex"]]})
            decision = validate_result(result, blind_material(effective, utterances), binary=binary)
            # Opening alternatives are one bounded attempt, not an instruction to shorten the body.
            if decision == "repair":
                decision = "reject" if binary else "needs_human"
        if decision == "repair":
            start = max(0, candidate["startUtteranceIndex"] - 12)
            end = min(len(utterances) - 1, candidate["endUtteranceIndex"] + 12)
            repair_material = {"accounts": candidate["account"], "fixedTags": profile["fixedTagsByAccount"],
                "repairInstruction": result["repairInstruction"],
                "previousRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                "source": source_rows(utterances, start, end)}
            repair_prompt = PRODUCER_INSTRUCTIONS + "\n本轮只修复正文的独立完整性、忠实性或跑题问题，保留完整故事所需展开；不能仅为开头吸引力缩短正文。只返回一个候选，不能换成无关选题。开头高光允许片内前置再接连续正文。"
            repair_prompt = repair_prompt.replace(f"{MIN_DURATION_S:g}~", f"{min_duration_s:g}~", 1)
            repair_prompt = repair_prompt.replace(f"{MIN_DURATION_S:g}秒", f"{min_duration_s:g}秒")
            # An oversized repair becomes an exception, never a silently truncated task.
            if input_bytes(repair_prompt, repair_material) <= int(
                    (manifest.get("isolatedTopics") or {}).get("requestBytes", 24000)):
                fix = call(f"repair-{index:04d}", repair_prompt, repair_material)
                repair_sessions = [fix["sessionId"]]
                proposals = fix["result"].get("proposals")
                if binary and proposals == [] and str(fix["result"].get("noCandidatesReason") or "").strip():
                    repair_history.append({"instruction": result["repairInstruction"],
                        "beforeRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                        "afterRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                        "unsuccessfulReason": fix["result"]["noCandidatesReason"]})
                    return {"topicIndex": index, "decision": "reject", "sessionIds": [*sessions, *repair_sessions],
                        "effectiveCandidate": candidate, "review": result, "openingAssessment": opening,
                        "initialReview": initial_review, "repairHistory": repair_history,
                        "openingSearches": opening_searches}
                if not isinstance(proposals, list) or len(proposals) != 1:
                    raise IsolatedAgentError("修复必须只返回一个候选")
                proposed = {**proposals[0], "topicIndex": 1}
                if not start <= proposed["startUtteranceIndex"] <= proposed["endUtteranceIndex"] <= end:
                    raise IsolatedAgentError("修复越过提供的原文")
                if (proposed["endUtteranceIndex"] < candidate["startUtteranceIndex"]
                        or proposed["startUtteranceIndex"] > candidate["endUtteranceIndex"]):
                    raise IsolatedAgentError("修复换成了无关范围")
                def validate_repair(item):
                    if not start <= item["startUtteranceIndex"] <= item["endUtteranceIndex"] <= end:
                        raise TopicProposalError("修复越过提供的原文")
                    if (item["endUtteranceIndex"] < candidate["startUtteranceIndex"]
                            or item["startUtteranceIndex"] > candidate["endUtteranceIndex"]):
                        raise TopicProposalError("修复换成了无关范围")
                    if (item["startUtteranceIndex"] == candidate["startUtteranceIndex"]
                            and item["endUtteranceIndex"] == candidate["endUtteranceIndex"]
                            and candidate.get("overlapReason")
                            and not _normalize_overlap_reason(item.get("overlapReason"))):
                        # A one-item repair cannot see other topics. When the
                        # body is unchanged, retain the existing comparison;
                        # do not replace it with 'no previous candidate'.
                        item = {**item, "overlapReason": candidate["overlapReason"]}
                    return validate_topic_payload({"batchId": batch_id,
                        "sourceFingerprint": source_fingerprint(utterances), "proposals": [{**item, "topicIndex": 1}]},
                        utterances, batch_id=batch_id, fingerprint=source_fingerprint(utterances),
                        profile=profile, min_duration_s=min_duration_s)[0]
                try:
                    checked = validate_repair(proposed)
                except TopicProposalError as error:
                    if not binary:
                        raise
                    fixed_schema = call(f"repair-{index:04d}-schema2", repair_prompt +
                        "\n本次仅纠正修复输出的字段校验错误，不另换题，不进行第二次业务修复。",
                        {**repair_material, "previousResult": fix["result"], "validationError": str(error)})
                    repair_sessions.append(fixed_schema["sessionId"])
                    proposals = fixed_schema["result"].get("proposals")
                    if not isinstance(proposals, list) or len(proposals) != 1:
                        raise IsolatedAgentError("修复字段纠错必须只返回一个候选")
                    checked = validate_repair(proposals[0])
                effective = {**checked, "topicIndex": index}
                if prepare_candidate:
                    effective["repairDirective"] = result["repairInstruction"]
                    effective = prepare_candidate(effective, "re", call)
                repair_history.append({"instruction": result["repairInstruction"],
                    "beforeRange": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
                    "afterRange": [effective["startUtteranceIndex"], effective["endUtteranceIndex"]],
                    "overlapReasonSource": "original_candidate_same_range" if (
                        checked.get("overlapReason") and checked.get("overlapReason") == candidate.get("overlapReason")
                        and checked["startUtteranceIndex"] == candidate["startUtteranceIndex"]
                        and checked["endUtteranceIndex"] == candidate["endUtteranceIndex"]
                        and not _normalize_overlap_reason(proposals[0].get("overlapReason"))) else "repair_proposal"})
                material, result, opening, re_sessions = assess(effective, prefix="re")
                sessions += [*repair_sessions, *re_sessions]
                if effective.get("titleSessionId"):
                    sessions.append(effective["titleSessionId"])
                decision = validate_result(result, material, binary=binary)
                if search_enabled and body_is_sound(result) and opening["level"] in {"weak", "unknown"}:
                    effective, result, opening, ids, search_audit = search_opening(effective, result, opening, prefix="repick-")
                    sessions += ids
                    opening_searches.append(search_audit)
                    decision = validate_result(result, blind_material(effective, utterances), binary=binary)
            if decision == "repair":
                decision = "reject" if binary else "needs_human"
        return {"topicIndex": index, "decision": decision, "sessionIds": sessions,
                          "effectiveCandidate": effective, "review": result,
                          "openingAssessment": opening, "initialReview": initial_review,
                          "repairHistory": repair_history, "openingSearches": opening_searches}
    def evaluate_all(action, items):
        if workers == 1:
            return list(map(action, items))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="topic-review") as pool:
            return list(pool.map(action, items))

    decisions = evaluate_all(evaluate_body if body_first else evaluate, candidates)
    dedup_audit = finalize_overlaps(decisions, candidates, utterances, call, budget=budget)
    if body_first:
        from . import config
        from .title_agent import load_publish_lexicon, prepare_review_title
        publish_lexicon = None
        if (config.CORRECTION_LEXICON_BASE_TOKEN and config.CORRECTION_LEXICON_TABLE_ID
                and any(item["decision"] == "pass" for item in decisions)):
            publish_lexicon = load_publish_lexicon()
        decisions = evaluate_all(package_body, decisions)
        used_titles = set()
        for item in decisions:
            if item["decision"] != "pass":
                continue
            candidate = item["effectiveCandidate"]
            if candidate["publishTitle"] in used_titles:
                candidate, sessions = prepare_review_title(batch_id, candidate, utterances,
                    item["bodyReview"]["takeaway"], call, reserved_titles=sorted(used_titles),
                    publish_lexicon=publish_lexicon)
                item["effectiveCandidate"] = candidate
                item["sessionIds"].extend(sessions)
            used_titles.add(candidate["publishTitle"])
    approved = [item["effectiveCandidate"] for item in decisions if item["decision"] == "pass"]
    # Keep original stable D indices while checking duplicate boundaries across the approved set.
    if approved:
        validated = validate_topic_payload({"batchId": batch_id,
            "sourceFingerprint": source_fingerprint(utterances),
            "proposals": [{**c, "topicIndex": i} for i, c in enumerate(approved, 1)]},
            utterances, batch_id=batch_id, fingerprint=source_fingerprint(utterances),
            profile=profile, min_duration_s=min_duration_s)
        approved = [{**original, **c, "topicIndex": original["topicIndex"]} for c, original in zip(validated, approved)]
    report = {"version": 2, "binaryDecisions": binary, "batchId": batch_id, "reviewedAt": int(time.time() * 1000),
        "sourceFingerprint": source_fingerprint(utterances),
        "topicRoundKey": active_round["key"],
        "candidatesFingerprint": fingerprint(candidates), "generationAuditFingerprint": fingerprint(audit),
        "rulesFingerprint": _rules_fingerprint(policy),
        **dedup_audit, "approvedCandidates": approved,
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
