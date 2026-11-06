"""Bounded overlapping source windows, fresh producer sessions and audited merge."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json
from .ip_profiles import profile_from_manifest
from .isolated_agent import IsolatedAgentError, fingerprint, run_task
from .topic_rounds import current_round
from .topic_agent import (DURATION_RANGE, MIN_DURATION_S, SEMANTIC_COMPLETENESS_RULES,
                          TopicProposalError, apply_proposals, prepare_task, source_fingerprint, validate_topic_payload)

AUDIT_JSON = "topic-generation-audit.json"
SOURCE_WINDOW_OVERLAP_S = 600
POLICY = {"version": 1, "enabled": True, "backend": "fresh-hermes-no-tools-v1",
          "storyFirst": True, "openingSearch": True, "binaryDecisions": True, "humanTopicReview": True,
          "bodyFirstReview": True, "sourceWindowBytes": 60000, "requestBytes": 76000}
STORY_INSTRUCTIONS = """你先为直播原文识别完整故事或完整论述，不制作短切片、不写标题。
找出背景或问题、展开、结果或结论所在的连续范围。超过6分钟的完整故事也记录其范围，供下一步识别可独立成立的分点。
不要只寻找一句金句或一分钟知识点。窗口不含完整故事时明确标记缺口，
不要发明外部内容。只返回JSON：{"stories":[{"startUtteranceIndex":全局U编号,
"endUtteranceIndex":全局U编号,"summary":"这一整体在讲什么","complete":true或false,
"reason":"背景、展开和收束在哪里；若不完整说明缺什么"}]}。没有独立主题可返回空数组。"""
INSTRUCTIONS = f"正文时长为{DURATION_RANGE}（含两端）。" + """从提供的连续原文选出可独立发布的片段，不写传播标题。没有数量配额，
先依据storyMap保留符合时长且有价值的完整故事/论述，再选择可独立成立且观看价值不同的分点或相邻分点组合，
不机械穷举。没有storyMap时也先识别整体。整体超时且无法拆出合格分点时跳过。
只使用材料里的全局U编号。正文不能拼接不连续原文。
允许把正文内部<=5秒的连续原话作为片头高光，再接回连续正文；这是合法前置，不是拼接正文。
不得改写原文。没有合格内容就返回空proposals和原因。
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
        if "humanTopicReview" in policy and type(policy["humanTopicReview"]) is not bool:
            raise IsolatedAgentError("人工二审策略必须为布尔值")
        return True
    return False


def human_review_required(manifest: dict) -> bool:
    """Only explicitly registered batches wait for a human topic decision."""
    return enabled(manifest) and manifest["isolatedTopics"].get("humanTopicReview") is True


def source_rows(utterances: list, start: int, end: int) -> list:
    return [{"index": i, "startTime": u["start_time"], "endTime": u["end_time"], "text": u["text"]}
            for i, u in enumerate(utterances[start:end + 1], start)]


def validate_story_map(result: dict, start: int, end: int) -> list:
    stories = result.get("stories")
    if not isinstance(stories, list):
        raise IsolatedAgentError("完整故事识别缺少stories数组")
    for story in stories:
        if (not isinstance(story, dict)
                or type(story.get("startUtteranceIndex")) is not int
                or type(story.get("endUtteranceIndex")) is not int
                or not start <= story["startUtteranceIndex"] <= story["endUtteranceIndex"] <= end
                or type(story.get("complete")) is not bool
                or not str(story.get("summary") or "").strip()
                or not str(story.get("reason") or "").strip()):
            raise IsolatedAgentError("完整故事识别范围或说明无效")
    return stories


def source_windows(utterances: list, *, max_bytes: int = 16000) -> list[tuple[int, int]]:
    """Keep surrounding context for story mapping and clips at window boundaries.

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
        cutoff = utterances[end]["end_time"] - SOURCE_WINDOW_OVERLAP_S * 1000
        next_start = start
        while next_start <= end and utterances[next_start]["end_time"] <= cutoff:
            next_start += 1
        if next_start <= start:
            raise IsolatedAgentError(f"输入预算不能容纳{SOURCE_WINDOW_OVERLAP_S}秒重叠和新原文，请提高预算；未切断完整故事")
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
    from .subtitle_adjudication import prepare_job
    prepare_job(batch_id, execute=execute)
    task = prepare_task(batch_id)
    directory = job_dir(batch_id)
    utterances = read_json(directory / "semantic-source.json")["result"]["utterances"]
    profile = profile_from_manifest(manifest)
    proposals, sessions, coverage, generation_rejections, story_maps = [], [], [], [], []
    if execute is run_task:
        budget = int((manifest.get("isolatedTopics") or {}).get("requestBytes", 24000))
        execute = lambda folder, task_id, prompt, material: run_task(
            folder, task_id, prompt, material, max_input_bytes=budget)
    round_number = current_round(manifest)["number"]
    if round_number > 1:
        base_execute = execute
        def execute(folder, task_id, prompt, material):
            return base_execute(folder, f"{task_id}-r{round_number:04d}", prompt, material)
    windows = source_windows(utterances, max_bytes=int(
        (manifest.get("isolatedTopics") or {}).get("sourceWindowBytes", 16000)))
    for number, (start, end) in enumerate(windows, 1):
        print(f"[独立选题] 窗口 {number}/{len(windows)}，U{start}~U{end}", flush=True)
        story_material = {}
        if (manifest.get("isolatedTopics") or {}).get("storyFirst"):
            material = {"source": source_rows(utterances, start, end)}
            story_receipt = execute(directory, f"stories-{number:04d}", STORY_INSTRUCTIONS, material)
            sessions.append(story_receipt["sessionId"])
            try:
                stories = validate_story_map(story_receipt["result"], start, end)
            except IsolatedAgentError as error:
                story_receipt = execute(directory, f"stories-{number:04d}-schema2", STORY_INSTRUCTIONS,
                    {**material, "previousResult": story_receipt["result"], "validationError": str(error)})
                sessions.append(story_receipt["sessionId"])
                stories = validate_story_map(story_receipt["result"], start, end)
            story_material = {"storyMap": stories}
            story_maps.append({"window": number, "sessionId": story_receipt["sessionId"], "stories": stories})
            write_json(directory / "story-map.json", {"batchId": batch_id, "windows": story_maps})
        receipt = execute(directory, f"topics-{number:04d}", INSTRUCTIONS,
            {"batchId": batch_id, "accounts": profile["accounts"],
             "fixedTags": profile["fixedTagsByAccount"], **story_material,
             "source": source_rows(utterances, start, end)})
        sessions.append(receipt["sessionId"])
        result = receipt["result"]
        raw = result.get("proposals")
        if not isinstance(raw, list) or (not raw and not str(result.get("noCandidatesReason") or "").strip()):
            raise IsolatedAgentError("选题窗口必须返回候选或明确的无候选原因")
        def validate_window(items):
            for position, item in enumerate(items, 1):
                if not start <= item["startUtteranceIndex"] <= item["endUtteranceIndex"] <= end:
                    raise TopicProposalError("窗口选题越过实际提供的原文")
                # Validate each candidate before merge; numbering is assigned globally later.
                candidate = {**item, "topicIndex": 1}
                try:
                    validate_topic_payload({"batchId": batch_id, "sourceFingerprint": task["sourceFingerprint"],
                                            "proposals": [candidate]}, utterances,
                                           batch_id=batch_id, fingerprint=task["sourceFingerprint"], profile=profile)
                except TopicProposalError as error:
                    raise TopicProposalError(f"窗口候选第{position}条（原topicIndex={item.get('topicIndex')}，"
                        f"U{item['startUtteranceIndex']}~U{item['endUtteranceIndex']}）：{error}") from None
        try:
            validate_window(raw)
        except (TopicProposalError, KeyError, TypeError) as error:
            if not manifest.get("derivation"):
                raise
            # Preserve the failed receipt, retain every candidate, and ask a fresh
            # process to correct the concrete schema error once.
            fixed = execute(directory, f"topics-{number:04d}-schema2-v2", INSTRUCTIONS +
                "\n上次候选违反校验规则。本次只修正具体不合规字段，保持所有其他合法候选，不得静默删条。时间单位是毫秒，hook必须按实际起止相减<=5000，否则改null。",
                {"batchId": batch_id, "accounts": profile["accounts"],
                 "source": source_rows(utterances, start, end), **story_material, "previousResult": result,
                 "validationError": str(error)})
            sessions.append(fixed["sessionId"])
            raw = fixed["result"].get("proposals")
            if not isinstance(raw, list) or len(raw) != len(result["proposals"]):
                raise IsolatedAgentError("格式修正改变候选数量，停止而不丢弃候选")
            # A whole-window correction can overlook a second bad item. Repair
            # each remaining concrete schema failure once, returning only that
            # item, and leave all other candidates byte-for-byte unchanged.
            for position, item in enumerate(raw, 1):
                try:
                    validate_window([item])
                except TopicProposalError as remaining_error:
                    final_fix = execute(directory, f"topics-{number:04d}-point-{position:04d}", INSTRUCTIONS +
                        "\n这是指定候选最后一次结构纠错，只返回这一条候选的proposals数组。"
                        f"按毫秒时间戳计算{DURATION_RANGE}。不足{MIN_DURATION_S:g}秒时只能补当前意思的必要连续上下文，不能凑入无关句。",
                        {"batchId": batch_id, "accounts": profile["accounts"],
                         "source": source_rows(utterances, start, end), "targetPosition": position,
                         "previousCandidate": item, "validationError": str(remaining_error)})
                    sessions.append(final_fix["sessionId"])
                    replacements = final_fix["result"].get("proposals")
                    if replacements == [] and str(final_fix["result"].get("noCandidatesReason") or "").strip():
                        generation_rejections.append({"window": number, "position": position,
                            "candidate": item, "decision": "不要", "reason": final_fix["result"]["noCandidatesReason"],
                            "sessionId": final_fix["sessionId"], "constraint": "generation-duration-or-completeness"})
                        write_json(directory / "generation-rejections.json", {"batchId": batch_id,
                            "items": generation_rejections})
                        raw[position - 1] = None
                        continue
                    if not isinstance(replacements, list) or len(replacements) != 1:
                        raise IsolatedAgentError("定点结构纠错必须只返回目标候选")
                    validate_window(replacements)
                    raw[position - 1] = {**replacements[0], "topicIndex": item["topicIndex"]}
            raw = [item for item in raw if item is not None]
            validate_window(raw)
        proposals.extend(raw)
        coverage.append({"start": start, "end": end, "count": len(raw)})
    merged, merge_sessions = _merge(directory, proposals, utterances, execute)
    sessions += merge_sessions
    if len(sessions) != len(set(sessions)):
        raise IsolatedAgentError("生成任务复用了会话标识，拒绝推进")
    payload = {"version": 2, "batchId": batch_id, "topicRoundKey": task["topicRoundKey"],
               "sourceFingerprint": task["sourceFingerprint"],
               "proposals": merged, "noCandidatesReason": "所有窗口均未发现合格片段"}
    checked = validate_topic_payload(payload, utterances, batch_id=batch_id,
        fingerprint=source_fingerprint(utterances), profile=profile)
    audit = {"version": 1, "batchId": batch_id, "topicRoundKey": task["topicRoundKey"],
             "sourceFingerprint": task["sourceFingerprint"],
             "candidatesFingerprint": fingerprint(checked), "generationSessionIds": sessions,
             "coverage": coverage, "generationRejectionCount": len(generation_rejections),
             "minDurationSeconds": task["policy"]["duration"]["minSeconds"]}
    write_json(directory / "generation-rejections.json", {"batchId": batch_id,
        "items": generation_rejections})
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
