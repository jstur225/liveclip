"""Human-readable Feishu projection of the audited model decisions."""
from __future__ import annotations

import re

from .core.utils import ms_to_clock
from .source_display import source_from_manifest

REVIEW_FIELDS = [
    {"field_name": "AI审核结论", "type": 3, "property": {"options": [
        {"name": name} for name in ("通过", "修复后通过", "淘汰", "需人工判断")]}},
    {"field_name": "AI审核意见", "type": 1},
]
ROW_FIELDS = {
    "aiReviewVerdict": "AI审核结论", "aiReviewOpinion": "AI审核意见",
}
LABELS = {
    "audience": "谁会关心", "opening": "开头停留", "sustained": "持续观看",
    "payoff": "看完得到什么", "comments": "评论动机", "saves": "收藏动机",
    "shares": "转发动机", "follows": "关注动机", "accountFit": "账号匹配",
    "commercialValue": "潜在商业价值",
}
LEVEL_LABELS = {"strong": "强", "medium": "中", "weak": "弱", "unknown": "未知"}


def verdict_label(item: dict) -> str:
    if item["decision"] == "pass":
        return "修复后通过" if item.get("repairHistory") else "通过"
    return {"reject": "淘汰", "needs_human": "需人工判断"}[item["decision"]]


def brief_acceptance_reason(item: dict) -> str:
    """Keep a short reason from the final review, after any repair."""
    review = item["review"]
    reason = re.sub(r"^(?:建议保留|可以使用|保留|要)(?:[。；;，,：:\s]+|$)", "",
                    str(review["summary"]).strip())
    reason = reason or review["completenessReason"]
    reason = re.split(r"[。；;\n]", reason, maxsplit=1)[0].strip()
    return reason if len(reason) <= 80 else reason[:79] + "…"


def brief_rejection_reason(item: dict) -> str:
    """Summarize actual gate blockers, never a model summary that may say '要'."""
    if item.get("editorVersion") == "v3-fast" and item["decision"] == "reject":
        return item["bodyReview"]["reason"]
    if item.get("titleFailure"):
        reason = "正文通过，标题返工后仍未通过校验。" + item["titleFailure"]["reason"]
        return reason if len(reason) <= 80 else reason[:79] + "…"
    if item.get("deduplication"):
        value = item["deduplication"]
        reason = value["reason"]
        return f"与D{value['duplicateOf']}重复：" + (reason if len(reason) <= 48 else reason[:47] + "…")
    body = item.get("bodyReview") or {}
    body_dimensions = body.get("dimensions")
    if body and not body_dimensions:
        reason = body["reason"].strip()
        return reason if len(reason) <= 80 else reason[:79] + "…"
    review = item["review"]
    structural = []
    if not review["complete"]:
        structural.append("内容未独立讲完整")
    if not review["faithful"]:
        structural.append("关键原意无法确认")
    parts = ["、".join(structural)] if structural else []
    for key in ("opening", "sustained", "payoff", "accountFit", "audience"):
        dimension = (body_dimensions or review["dimensions"])[key]
        if dimension["level"] not in {"weak", "unknown"}:
            continue
        reason = str(dimension["reason"]).strip()
        # Weak dimensions often describe a strength first, followed by the
        # actual obstacle. Preserve the negative clause rather than the praise.
        reason = re.split(r"但是|不过|然而|但", reason)[-1]
        reason = re.split(r"[。；;\n]", reason)[0].strip(" ，,：:")
        if len(reason) > 38:
            clauses = reason.split("，")
            short = clauses[0]
            for clause in clauses[1:]:
                if len(short) + len(clause) + 1 > 38:
                    break
                short += "，" + clause
            reason = short if len(short) <= 38 else short[:37] + "…"
        label = "开头潜力" if body_dimensions and key == "opening" else LABELS[key]
        parts.append(f"{label}：{reason}")
        if len(parts) >= 2:
            break
    if not parts:
        if body_dimensions:
            strong_count = sum(body_dimensions[key]["level"] == "strong"
                               for key in ("audience", "opening", "sustained", "payoff", "accountFit"))
            parts.append(f"五项仅有{strong_count}项为强，未达到至少2项强的门槛")
        else:
            parts.append("关键指代或必要上下文无法确认")
    return "；".join(parts)


def presentation(item: dict, report: dict, utterances: list) -> dict:
    if item.get("editorVersion") == "v3-fast":
        c = item["effectiveCandidate"]
        e = item["bodyReview"]["evidence"][0]
        stamp = ms_to_clock(utterances[e["index"]]["start_time"], with_ms=False)
        note = item.get("titleFailure", {}).get("reason") or item["bodyReview"]["reason"]
        if c.get("draftTitleOnly"):
            note = "审核草稿使用临时题名，正式发布前请重新拟题。\n" + note
        return {"aiReviewVerdict": verdict_label(item),
                "aiReviewOpinion": f"{note}\n[{stamp}] {e['quote']}"}
    if item.get("bodyReview"):
        body = item["bodyReview"]
        body_dimensions = body.get("dimensions")
        evidence_first = "entryEvidence" in body
        reason = body["reason"] if item["decision"] == "pass" else brief_rejection_reason(item)
        lines = ["原因：" + reason]
        if body_dimensions:
            labels = {"audience": "受众", "opening": "开头潜力", "sustained": "持续观看",
                      "payoff": "观看收获", "accountFit": "账号匹配"}
            ratings = [f"{label}{LEVEL_LABELS[body_dimensions[key]['level']]}" for key, label in labels.items()]
            lines.append("初筛评级为" + "、".join(ratings))
        if evidence_first and body["audience"].strip():
            lines.append("观众：" + body["audience"])
        if item["review"]["dimensions"]["payoff"]["level"] in {"medium", "strong"}:
            lines.append("收获：" + body["takeaway"])
        if item["decision"] == "pass":
            label = "实际开头" if body_dimensions else "开头"
            lines.append(f"{label}：{item['openingAssessment']['reason']}")
        evidence = body["evidence"][0]
        stamp = ms_to_clock(utterances[evidence["index"]]["start_time"], with_ms=False)
        lines.append(f"依据：[{stamp}] {evidence['quote']}")
        repairs = item.get("repairHistory") or []
        if any(step.get("kind") == "body_boundary" for step in repairs):
            lines.append("正文：已调整切口并独立复审")
        if any(step.get("kind") == "opening_selection" for step in repairs):
            lines.append("高光：已换成片内原话，正文范围保持原样")
        return {"aiReviewVerdict": verdict_label(item), "aiReviewOpinion": "\n".join(lines)}
    review = item["review"]
    blockers = []
    if item.get("deduplication"):
        blockers.append(brief_rejection_reason(item))
    if not review["complete"]:
        blockers.append("当前片段语义不完整")
    if not review["faithful"]:
        blockers.append("省略内容影响原意")
    for key in ("audience", "opening", "sustained", "payoff", "accountFit"):
        dimension = review["dimensions"][key]
        if dimension["level"] in {"weak", "unknown"}:
            blockers.append(f"{LABELS[key]}：{dimension['reason']}")
    evidence, seen = [], set()
    all_evidence = list(review["evidence"])
    for value in review["dimensions"].values():
        all_evidence.extend(value["evidence"])
    for value in all_evidence:
        key = (value["index"], value["quote"])
        if key in seen:
            continue
        seen.add(key)
        stamp = ms_to_clock(utterances[value["index"]]["start_time"], with_ms=False)
        evidence.append(f"[{stamp}] {value['quote']}")
    repairs = []
    for number, step in enumerate(item.get("repairHistory") or [], 1):
        def clock_range(bounds):
            return (ms_to_clock(utterances[bounds[0]]["start_time"], with_ms=False) + "~"
                    + ms_to_clock(utterances[bounds[1]]["end_time"], with_ms=False))
        repairs.append(f"第{number}次：{step['instruction']}\n"
                       f"范围：{clock_range(step['beforeRange'])} → {clock_range(step['afterRange'])}")
        if step.get("unsuccessfulReason"):
            repairs.append("无法完成修复：" + step["unsuccessfulReason"])
    if repairs:
        repairs.insert(0, "修复前：" + item["initialReview"]["summary"])
        repairs.append("复审结果：" + verdict_label(item))
    # One readable cell. Full per-dimension evidence remains in the structured report.
    summary = review["summary"]
    if report.get("binaryDecisions") and item["decision"] == "reject":
        summary = "本轮不要；" + ("；".join(blockers) if blockers else
            "关键指代或必要上下文尚未核实，不能确认当前方案达到要求")
    lines = ["原因：" + summary,
        f"完整性：{'完整' if review['complete'] else '不完整'}，"
        f"{'保持原意' if review['faithful'] else '原意受影响'}；{review['completenessReason']}"]
    if blockers:
        lines.append("影响决定：" + "；".join(blockers))
    main = ("audience", "opening", "sustained", "payoff", "accountFit")
    lines.append("传播：" + "；".join(
        f"{LABELS[key]}：{review['dimensions'][key]['reason']}" for key in main))
    lines.append("互动倾向：" + "，".join(
        f"{LABELS[key]}{LEVEL_LABELS[review['dimensions'][key]['level']]}"
        for key in ("comments", "saves", "shares", "follows")))
    lines.append("依据：" + "；".join(evidence[:3]))
    if repairs:
        lines.append("修复：" + "；".join(repairs))
    return {"aiReviewVerdict": verdict_label(item), "aiReviewOpinion": "\n".join(lines)}


def exception_rows(manifest: dict, report: dict, utterances: list) -> list:
    rows = []
    for item in report["items"]:
        if item["decision"] == "pass":
            continue
        candidate = item["effectiveCandidate"]
        start, end = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
        uncertain = item["decision"] == "needs_human"
        rows.append({
            "batchId": manifest["batchId"], "index": item["topicIndex"],
            "title": f"D{item['topicIndex']}｜{candidate['coreViewpoint']}",
            "coreViewpoint": candidate["coreViewpoint"], "account": candidate["account"],
            "source": source_from_manifest(manifest, utterances[start]["start_time"], utterances[end]["end_time"]),
            "content": "\n".join(
                f"[{ms_to_clock(row['start_time'], with_ms=False)}] {row['text']}"
                for row in utterances[start:end + 1]),
            "uRange": f"U{start:04d} - U{end:04d}",
            "materialType": ((manifest.get("orchestration") or {}).get("origin") or {}).get("materialType", ""),
            "status": "待选" if uncertain else "AI弃选",
            "productionProgress": "需人工处理" if uncertain else "未选中·不制作",
            "progressNote": "AI审核需人工判断，未纳入本轮制作" if uncertain else
                f"AI结论：不要；原因：{brief_rejection_reason(item)}；未纳入本轮制作。",
            **presentation(item, report, utterances),
        })
    return rows
