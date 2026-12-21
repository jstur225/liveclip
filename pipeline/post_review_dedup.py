"""Recheck overlaps introduced by body repairs without rerunning content review."""
from __future__ import annotations

from .isolated_agent import IsolatedAgentError, fingerprint, input_bytes
from .isolated_topics import source_rows
from .topic_agent import _overlap_ratio, _spoken_key
from .topic_editorial_policy import COMPARISON_RULES

LEGACY_INSTRUCTIONS = """你是未参加选题、修复和内容评分的独立去重核验者。只根据提供的连续原话比较两条切片的观看价值。
完整故事与独立分点、不同相邻分点组合可以共存；不能只因重叠或长短不同就淘汰。
若只是相同意思换措辞、加减尾句，且没有不同的观看收获，应只保留已有候选。
若保留新候选，明确指出它比已有候选多了什么独立内容、对象或收获；不得仅写“没有前序候选”。
不改正文、标题、账号或开头，不根据已有评分作判断。返回JSON：
{"keepNew":true或false,"reason":"至少8字，具体说明观看价值差异或重复原因",
"evidence":[{"index":提供的全局U编号,"quote":"该U原文连续引语"}]}。必须有原文证据。"""
LEGACY_RULES_FP = fingerprint({"version": 1, "instructions": LEGACY_INSTRUCTIONS})
INSTRUCTIONS = LEGACY_INSTRUCTIONS.replace(
    "完整故事与独立分点、不同相邻分点组合可以共存；不能只因重叠或长短不同就淘汰。",
    "同一问题默认只留一个版本；整体与局部并存须有不同具体问题或独立案例及额外发布价值。"
) + COMPARISON_RULES
RULES_FP = fingerprint({"version": 2, "instructions": INSTRUCTIONS})


def bounds(candidate):
    return candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]


def validate_check(result, rows):
    available = {row["index"]: row["text"] for row in rows}
    evidence = result.get("evidence")
    if (type(result.get("keepNew")) is not bool or len(str(result.get("reason") or "").strip()) < 8
            or not isinstance(evidence, list) or not evidence):
        raise IsolatedAgentError("返工后去重缺少明确结论、具体原因或原文证据")
    for value in evidence:
        if (not isinstance(value, dict) or type(value.get("index")) is not int
                or value["index"] not in available or not isinstance(value.get("quote"), str)
                or not value["quote"].strip() or value["quote"] not in available[value["index"]]):
            raise IsolatedAgentError("返工后去重证据不是对应原文连续引语")


def finalize(decisions, originals, utterances, call, *, budget):
    original = {c["topicIndex"]: c for c in originals}
    kept = []
    for item in decisions:
        if item["decision"] != "pass":
            continue
        candidate = item["effectiveCandidate"]
        explanations = []
        for previous_item in kept:
            previous = previous_item["effectiveCandidate"]
            if _overlap_ratio(previous, candidate, utterances) < .60:
                continue
            other = previous_item["topicIndex"]
            if bounds(previous) == bounds(candidate):
                exclusion = {"kind": "exact_range", "duplicateOf": other,
                             "reason": "正文范围完全相同，保留一条避免重复制作"}
            elif _spoken_key(previous["coreViewpoint"]) == _spoken_key(candidate["coreViewpoint"]):
                exclusion = {"kind": "same_core", "duplicateOf": other,
                             "reason": "正文高度重叠且核心观点相同，保留一条避免重复制作"}
            else:
                changed = (bounds(candidate) != bounds(original[item["topicIndex"]])
                           or bounds(previous) != bounds(original[other]))
                if not changed and candidate.get("overlapReason"):
                    continue
                a = min(bounds(previous)[0], bounds(candidate)[0])
                b = max(bounds(previous)[1], bounds(candidate)[1])
                rows = source_rows(utterances, a, b)
                material = {"new": {"topicIndex": item["topicIndex"], "range": list(bounds(candidate)),
                                     "account": candidate["account"]},
                            "previous": {"topicIndex": other, "range": list(bounds(previous)),
                                         "account": previous["account"]},
                            "source": [{"index": row["index"], "text": row["text"]} for row in rows]}
                if input_bytes(INSTRUCTIONS, material) > budget:
                    raise IsolatedAgentError("返工后重叠比较超过预算，未截断原文或伪造差异")
                task = f"postmerge-{item['topicIndex']:04d}-{other:04d}"
                receipt = call(task, INSTRUCTIONS, material)
                item["sessionIds"].append(receipt["sessionId"])
                try:
                    validate_check(receipt["result"], rows)
                except IsolatedAgentError as error:
                    retry = {**material, "validationError": str(error)}
                    if input_bytes(INSTRUCTIONS, retry) > budget:
                        raise
                    receipt = call(task + "-schema2", INSTRUCTIONS, retry)
                    item["sessionIds"].append(receipt["sessionId"])
                    validate_check(receipt["result"], rows)
                result = receipt["result"]
                check = {"otherTopicIndex": other, "sessionId": receipt["sessionId"], "result": result}
                item.setdefault("postRepairOverlapChecks", []).append(check)
                if result["keepNew"]:
                    explanations.append(f"与D{other}：{result['reason'].strip()}")
                    continue
                exclusion = {"kind": "same_viewing_value", "duplicateOf": other, "reason": result["reason"].strip()}
            item["decision"] = "reject"
            item["deduplication"] = exclusion
            break
        if item["decision"] == "pass":
            if explanations:
                candidate["overlapReason"] = "；".join(filter(None, [candidate.get("overlapReason"), *explanations]))
            kept.append(item)
    return {"postReviewDedupVersion": 2, "postReviewDedupFingerprint": RULES_FP}


def validate_audit(report, utterances):
    has_audit = any(i.get("deduplication") or i.get("postRepairOverlapChecks") for i in report["items"])
    if report.get("postReviewDedupVersion") is None:
        if has_audit:
            raise IsolatedAgentError("返工后去重缺少策略审计")
        return
    version = report.get("postReviewDedupVersion")
    expected = {1: LEGACY_RULES_FP, 2: RULES_FP}
    if type(version) is not int or version not in expected or report.get("postReviewDedupFingerprint") != expected[version]:
        raise IsolatedAgentError("返工后去重策略已变化")
    kept = {}
    for item in report["items"]:
        candidate = item["effectiveCandidate"]
        for check in item.get("postRepairOverlapChecks") or []:
            previous = kept.get(check.get("otherTopicIndex"))
            if (not previous or _overlap_ratio(previous, candidate, utterances) < .60
                    or check.get("sessionId") not in item["sessionIds"]):
                raise IsolatedAgentError("返工后去重比较对象或独立会话无效")
            a, b = min(bounds(previous)[0], bounds(candidate)[0]), max(bounds(previous)[1], bounds(candidate)[1])
            validate_check(check.get("result") or {}, source_rows(utterances, a, b))
        exclusion = item.get("deduplication")
        if exclusion:
            previous = kept.get(exclusion.get("duplicateOf"))
            if (item["decision"] != "reject" or not previous
                    or _overlap_ratio(previous, candidate, utterances) < .60):
                raise IsolatedAgentError("去重淘汰缺少对应的已保留候选")
            kind = exclusion.get("kind")
            if kind == "exact_range":
                valid = bounds(previous) == bounds(candidate)
            elif kind == "same_core":
                valid = _spoken_key(previous["coreViewpoint"]) == _spoken_key(candidate["coreViewpoint"])
            elif kind == "same_viewing_value":
                valid = any(c["otherTopicIndex"] == exclusion["duplicateOf"] and c["result"]["keepNew"] is False
                            and c["result"]["reason"].strip() == exclusion["reason"]
                            for c in item.get("postRepairOverlapChecks") or [])
            else:
                valid = False
            if not valid:
                raise IsolatedAgentError("去重淘汰原因与原文范围或独立判断不一致")
        elif any(c["result"]["keepNew"] is False for c in item.get("postRepairOverlapChecks") or []):
            raise IsolatedAgentError("去重判断淘汰却被放行")
        # Deduplication compares the retained bodies before title packaging.
        if item["decision"] == "pass" or item.get("titleFailure"):
            kept[item["topicIndex"]] = candidate
