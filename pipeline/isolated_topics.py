"""Bounded overlapping source windows, fresh producer sessions and audited merge."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json
from .ip_profiles import profile_from_manifest
from .isolated_agent import IsolatedAgentError, fingerprint, run_task
from .topic_agent import (MAX_DURATION_S, SEMANTIC_COMPLETENESS_RULES,
                          apply_proposals, prepare_task, source_fingerprint, validate_topic_payload)

AUDIT_JSON = "topic-generation-audit.json"
POLICY = {"version": 1, "enabled": True, "backend": "fresh-hermes-no-tools-v1"}
INSTRUCTIONS = """从提供的连续原文选出可独立发布的片段，不写传播标题。没有数量配额，
完整故事、独立分点和相邻分点组合都可以，不机械穷举。只使用材料里的全局U编号。
每条40~600秒；不能拼接不连续原文。不得改写原文。没有合格内容就返回空proposals和原因。
每条包括 topicIndex(从1连续), startUtteranceIndex, endUtteranceIndex,
coreViewpoint(事实性工作名称), account(任务允许的一个账号组成数组), aiTags(两个2~4字低敏主题词),
keywords(2~6个确实出现在原文的词), openingReason, closingReason, completenessReason,
selectionReason, overlapReason(与前面候选有重叠时说明差异), hook(null或正文第5秒后的连续1~3句，
总长不超过5秒的startUtteranceIndex/endUtteranceIndex/reason对象)。
只返回 {"proposals": [...], "noCandidatesReason": "..."}。
完整性要求：\n""" + "\n".join(SEMANTIC_COMPLETENESS_RULES)


def enabled(manifest: dict) -> bool:
    policy = manifest.get("isolatedTopics") or {}
    if policy.get("enabled") is True:
        if policy.get("version") != 1 or policy.get("backend", POLICY["backend"]) != POLICY["backend"]:
            raise IsolatedAgentError("不支持的独立选题契约，禁止回退旧会话执行")
        return True
    return False


def source_rows(utterances: list, start: int, end: int) -> list:
    return [{"index": i, "startTime": u["start_time"], "endTime": u["end_time"], "text": u["text"]}
            for i, u in enumerate(utterances[start:end + 1], start)]


def source_windows(utterances: list, *, max_bytes: int = 16000) -> list[tuple[int, int]]:
    """600s overlap ensures any permitted <=600s clip can cross a chunk boundary.

    If the configured byte budget cannot hold that overlap plus forward progress,
    fail explicitly instead of silently losing a whole story.
    """
    windows = []
    start = 0
    while start < len(utterances):
        end = start - 1
        size = 2
        for i in range(start, len(utterances)):
            size += len(json.dumps(source_rows(utterances, i, i)[0], ensure_ascii=False).encode("utf-8")) + 2
            if size > max_bytes:
                break
            end = i
        if end < start:
            raise IsolatedAgentError("单句超过选题输入预算，未截断原文")
        windows.append((start, end))
        if end == len(utterances) - 1:
            break
        cutoff = utterances[end]["end_time"] - MAX_DURATION_S * 1000
        next_start = start
        while next_start <= end and utterances[next_start]["end_time"] <= cutoff:
            next_start += 1
        if next_start <= start:
            raise IsolatedAgentError("输入预算不能容纳600秒重叠和新原文，请提高预算；未切断完整故事")
        start = next_start
    return windows


def _merge(directory: Path, proposals: list, utterances: list, execute) -> tuple[list, list]:
    kept, sessions, seen = [], [], set()
    for raw in proposals:
        item = dict(raw)
        key = (item["startUtteranceIndex"], item["endUtteranceIndex"])
        if key in seen:
            continue
        seen.add(key)
        overlaps = []
        a, b = key
        for prev in kept:
            c, d = prev["startUtteranceIndex"], prev["endUtteranceIndex"]
            overlap = max(0, min(utterances[b]["end_time"], utterances[d]["end_time"])
                          - max(utterances[a]["start_time"], utterances[c]["start_time"]))
            shorter = min(utterances[b]["end_time"] - utterances[a]["start_time"],
                          utterances[d]["end_time"] - utterances[c]["start_time"])
            if overlap / max(1, shorter) >= .60:
                overlaps.append(prev)
        item["topicIndex"] = len(kept) + 1
        if overlaps:
            start = min(a, *(p["startUtteranceIndex"] for p in overlaps))
            end = max(b, *(p["endUtteranceIndex"] for p in overlaps))
            receipt = execute(directory, f"merge-{len(seen):04d}",
                "比较新候选与已有候选。只有相同意思换措辞或加减尾句就不保留；整体与独立分点、"
                "不同相邻分点组合允许共存。不写标题，不改原文。返回"
                '{"keepNew":true或false,"overlapReason":"指出对应D编号及核心意思、范围和观看价值的差异"}。',
                {"new": item, "previous": overlaps, "source": source_rows(utterances, start, end)})
            sessions.append(receipt["sessionId"])
            decision = receipt["result"]
            if type(decision.get("keepNew")) is not bool:
                raise IsolatedAgentError("合并结果缺少明确的 keepNew")
            if not decision["keepNew"]:
                continue
            item["overlapReason"] = decision.get("overlapReason", "")
        kept.append(item)
    return kept, sessions


def run(batch_id: str, *, execute=run_task) -> dict:
    manifest = read_manifest(batch_id)
    if not enabled(manifest) or manifest.get("stage") not in {"corrected", "sanitized"}:
        raise IsolatedAgentError("独立选题要求已启用的新流程且处于 corrected/sanitized")
    task = prepare_task(batch_id)
    directory = job_dir(batch_id)
    utterances = read_json(directory / "semantic-source.json")["result"]["utterances"]
    profile = profile_from_manifest(manifest)
    proposals, sessions, coverage = [], [], []
    windows = source_windows(utterances)
    for number, (start, end) in enumerate(windows, 1):
        print(f"[独立选题] 窗口 {number}/{len(windows)}，U{start}~U{end}", flush=True)
        receipt = execute(directory, f"topics-{number:04d}", INSTRUCTIONS,
            {"batchId": batch_id, "accounts": profile["accounts"],
             "fixedTags": profile["fixedTagsByAccount"], "source": source_rows(utterances, start, end)})
        sessions.append(receipt["sessionId"])
        result = receipt["result"]
        raw = result.get("proposals")
        if not isinstance(raw, list) or (not raw and not str(result.get("noCandidatesReason") or "").strip()):
            raise IsolatedAgentError("选题窗口必须返回候选或明确的无候选原因")
        for item in raw:
            if not start <= item["startUtteranceIndex"] <= item["endUtteranceIndex"] <= end:
                raise IsolatedAgentError("窗口选题越过实际提供的原文")
            # Validate each candidate before merge; numbering is assigned globally later.
            candidate = {**item, "topicIndex": 1}
            validate_topic_payload({"batchId": batch_id, "sourceFingerprint": task["sourceFingerprint"],
                                    "proposals": [candidate]}, utterances,
                                   batch_id=batch_id, fingerprint=task["sourceFingerprint"], profile=profile)
            proposals.append(item)
        coverage.append({"start": start, "end": end, "count": len(raw)})
    merged, merge_sessions = _merge(directory, proposals, utterances, execute)
    sessions += merge_sessions
    if len(sessions) != len(set(sessions)):
        raise IsolatedAgentError("生成任务复用了会话标识，拒绝推进")
    payload = {"version": 2, "batchId": batch_id, "sourceFingerprint": task["sourceFingerprint"],
               "proposals": merged, "noCandidatesReason": "所有窗口均未发现合格片段"}
    checked = validate_topic_payload(payload, utterances, batch_id=batch_id,
        fingerprint=source_fingerprint(utterances), profile=profile)
    audit = {"version": 1, "batchId": batch_id, "sourceFingerprint": task["sourceFingerprint"],
             "candidatesFingerprint": fingerprint(checked), "generationSessionIds": sessions,
             "coverage": coverage}
    write_json(directory / "topic-proposals.json", payload)
    write_json(directory / AUDIT_JSON, audit)
    return apply_proposals(batch_id)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run", choices=["run"])
    parser.add_argument("--job", required=True)
    args = parser.parse_args()
    result = run(args.job)
    print(json.dumps({"batchId": args.job, "candidateCount": result["candidateCount"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
