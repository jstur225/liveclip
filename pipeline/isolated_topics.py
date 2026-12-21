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
from .topic_editorial_policy import COMPARISON_RULES
from .topic_agent import (DURATION_RANGE, SEMANTIC_COMPLETENESS_RULES,
                          TopicDurationError, TopicProposalError, apply_proposals, prepare_task,
                          source_fingerprint, validate_topic_payload)

AUDIT_JSON = "topic-generation-audit.json"
SOURCE_WINDOW_OVERLAP_S = 600
POLICY = {"version": 1, "enabled": True, "backend": "fresh-hermes-no-tools-v1",
          "storyFirst": True, "openingSearch": True, "binaryDecisions": True, "humanTopicReview": True,
          "bodyFirstReview": True, "evidenceFirstReview": True,
          "sourceWindowBytes": 60000, "requestBytes": 76000}
STORY_INSTRUCTIONS = """你先为直播原文识别完整故事或完整论述，不制作短切片、不写标题。
找出背景或问题、展开、结果或结论所在的连续范围。超过6分钟的完整故事也记录其范围，供下一步识别可独立成立的分点。
不要只寻找一句金句或一分钟知识点。窗口不含完整故事时明确标记缺口，
不要发明外部内容。只返回JSON：{"stories":[{"startUtteranceIndex":全局U编号,
"endUtteranceIndex":全局U编号,"summary":"这一整体在讲什么","complete":true或false,
"reason":"背景、展开和收束在哪里；若不完整说明缺什么"}]}。没有独立主题可返回空数组。"""
INSTRUCTIONS = f"正文时长为{DURATION_RANGE}（含两端）。" + """从提供的连续原文选出可独立发布的片段，不写传播标题。没有数量配额，
先依据storyMap识别一个问题从提出到讲完的自然范围，保留有价值的完整故事、论述、案例或互动。
同一问题默认只交付一个版本；另留短片必须有不同具体问题或独立案例以及额外发布价值，不枚举嵌套组合。
没有storyMap时也先识别整体。整体超时沿自然子问题拆分，无法拆出合格内容时跳过。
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
EVIDENCE_FIRST_GENERATION = f"""正文时长为{DURATION_RANGE}（含两端）。先找观众值得看的那个点，再决定起止。
结合storyMap看完整故事，也要看故事内外的问答、具体判断、例子、经历、反差、演示讲解和局部发现。
先问谁会在什么处境下关心、正文已经给出什么、哪句原话兑现；按这三个答案为当前看点定连续范围，
需要背景、过程或结果时保留它们。普通寒暄、复述和下一话题不用纳入边界。原开头慢时先试另一自然切口，
但不能移走关键条件、否定或转折。短问答可以直接给答案，不为了显得有节奏强加展开，不填五维评级。
selectionReason 写清具体观众和看完所得；openingReason 和 closingReason 解释切口依据。仍严格执行本任务的时长、
连续原话、账号和去重规则。正文候选只填 hook=null，标题与高光由后续阶段处理。不输出推荐排序或备选档位。
只使用所给全局U编号，不能跳接、改写或编造原话。相同范围或只换措辞的选题只留一条。
覆盖较短片段达到60%时，overlapReason说明与此前候选在核心意思、范围和观看收获上的差异。
每条包含 topicIndex（从1连续）、startUtteranceIndex、endUtteranceIndex、coreViewpoint（事实性工作名称）、
account（任务允许的一个账号组成的数组）、aiTags（两个2～4字的相关主题词，不填固定Tag）、
keywords（2～6个确实出现在正文的原词）、openingReason、closingReason、completenessReason、selectionReason、overlapReason、hook。
仅返回JSON对象，包含 proposals 数组和 noCandidatesReason；无合格选题时返回空数组及具体原因，不凑数。
完整性要求：\n""" + "\n".join(SEMANTIC_COMPLETENESS_RULES)


def enabled(manifest: dict) -> bool:
    policy = manifest.get("isolatedTopics") or {}
    if policy.get("enabled") is True:
        from . import codex_isolated
        if policy.get("version") != 1 or policy.get("backend", POLICY["backend"]) not in (POLICY["backend"], codex_isolated.POLICY):
            raise IsolatedAgentError("不支持的独立选题契约，禁止回退旧会话执行")
        if "humanTopicReview" in policy and type(policy["humanTopicReview"]) is not bool:
            raise IsolatedAgentError("人工二审策略必须为布尔值")
        if ("evidenceFirstReview" in policy and (type(policy["evidenceFirstReview"]) is not bool
                or (policy["evidenceFirstReview"] and (policy.get("bodyFirstReview") is not True
                                                      or policy.get("fiveDimensionReview") is True)))):
            raise IsolatedAgentError("选题证据策略要求正文优先，不能同时启用五维放行")
        return True
    return False


def human_review_required(manifest: dict) -> bool:
    """Only explicitly registered batches wait for a human topic decision."""
    return enabled(manifest) and manifest["isolatedTopics"].get("humanTopicReview") is True


def five_dimension_review(policy: dict) -> bool:
    return (policy.get("bodyFirstReview") is True and policy.get("fiveDimensionReview") is True
            and policy.get("wholeSource") is not True)


def evidence_first_review(policy: dict) -> bool:
    return policy.get("evidenceFirstReview") is True and policy.get("wholeSource") is not True


def source_rows(utterances: list, start: int, end: int) -> list:
    return [{"index": i, "startTime": u["start_time"], "endTime": u["end_time"], "text": u["text"]}
            for i, u in enumerate(utterances[start:end + 1], start)]


def _budget_source(prompt, material, budget):
    """Lossless column encoding only when repeated source keys exceed the budget."""
    from .isolated_agent import input_bytes
    rows = material.get('source')
    if not rows or input_bytes(prompt, material) <= budget:
        return material
    columns = ['index', 'startTime', 'endTime', 'text']
    if 'sourceColumns' in material or not all(isinstance(r, dict) and set(r) == set(columns) for r in rows):
        return material
    return {**material, 'sourceColumns': columns, 'source': [[r[k] for k in columns] for r in rows]}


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
                COMPARISON_RULES + "比较新候选与已有候选。同一问题的嵌套删减版不能仅因更短或独立听懂就另留。"
                "新稿包含已有局部未讲完的必要展开时，须按完整论述的价值判断，不能因为先保留了短稿就否定完整稿。"
                "不写标题，不改原文。返回"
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


def generate_whole_source(batch_id: str, task: dict, *, execute=run_task) -> tuple[dict, dict]:
    manifest = read_manifest(batch_id)
    directory = job_dir(batch_id)
    utterances = read_json(directory / "semantic-source.json")["result"]["utterances"]
    profile = profile_from_manifest(manifest)
    end = len(utterances) - 1
    prompt = (
        "这是一条已录制的完整口播。生成恰好一个选题，正文覆盖所给首句到末句，"
        "保留所有分点、收束及原有结尾，时长以原文为准。禁止拆分、删句、改写或加高光。"
        "不写传播标题。只返回 JSON 对象 {proposals:[{topicIndex:1,startUtteranceIndex,"
        "endUtteranceIndex,coreViewpoint,account,aiTags,keywords,openingReason,closingReason,"
        "completenessReason,selectionReason,overlapReason,hook}]}。"
        "coreViewpoint 为事实性工作名称，account 是选定账号组成的单元素数组，"
        "aiTags 是两个2至4字的主题词，keywords 是2至6个确实出现在原文中的词。"
        "用完整句说明开头、结尾、完整性及入选理由。overlapReason 为空字符串，hook 为 null。"
    )
    material = {"accounts": profile["accounts"], "fixedTags": profile["fixedTagsByAccount"],
                "source": source_rows(utterances, 0, end)}
    if execute is run_task:
        budget = int(manifest["isolatedTopics"].get("requestBytes", 76000))
        execute = lambda folder, name, instructions, data: run_task(
            folder, name, instructions, data, max_input_bytes=budget)
    sessions = []
    for attempt in (1, 2):
        receipt = execute(directory, f"whole-source-r{current_round(manifest)['number']:04d}-{attempt}",
                          prompt, material)
        sessions.append(receipt["sessionId"])
        payload = {"version": 2, "batchId": batch_id, "topicRoundKey": task["topicRoundKey"],
                   "sourceFingerprint": task["sourceFingerprint"],
                   "proposals": receipt["result"].get("proposals")}
        try:
            checked = validate_topic_payload(
                payload, utterances, batch_id=batch_id, fingerprint=source_fingerprint(utterances),
                profile=profile, whole_source=True)
            break
        except TopicProposalError as error:
            if attempt == 2:
                raise
            material = {**material, "previousResult": receipt["result"], "validationError": str(error)}
    audit = {"version": 1, "batchId": batch_id, "topicRoundKey": task["topicRoundKey"],
             "sourceFingerprint": task["sourceFingerprint"], "wholeSource": True,
             "candidatesFingerprint": fingerprint(checked), "generationSessionIds": sessions,
             "coverage": [{"start": 0, "end": end, "count": 1}], "generationRejectionCount": 0}
    return payload, audit


def run(batch_id: str, *, execute=run_task) -> dict:
    manifest = read_manifest(batch_id)
    if manifest.get("orchestration", {}).get("workflowVersion") == "v3-fast":
        from .fast_topics import run as fast_run
        return fast_run(batch_id, execute=execute)
    if not enabled(manifest) or manifest.get("stage") not in {"corrected", "sanitized"}:
        raise IsolatedAgentError("独立选题要求已启用的新流程且处于 corrected/sanitized")
    from .subtitle_adjudication import prepare_job
    try:
        prepare_job(batch_id, execute=execute)
    except IsolatedAgentError as error:
        raise IsolatedAgentError(f"母片字幕裁决失败：{error}") from None
    task = prepare_task(batch_id)
    directory = job_dir(batch_id)
    if manifest["isolatedTopics"].get("wholeSource") is True:
        payload, audit = generate_whole_source(batch_id, task, execute=execute)
        write_json(directory / "topic-proposals.json", payload)
        write_json(directory / AUDIT_JSON, audit)
        return apply_proposals(batch_id)
    utterances = read_json(directory / "semantic-source.json")["result"]["utterances"]
    profile = profile_from_manifest(manifest)
    proposals, sessions, coverage, generation_rejections, story_maps = [], [], [], [], []
    if execute is run_task:
        budget = int((manifest.get("isolatedTopics") or {}).get("requestBytes", 24000))
        execute = lambda folder, task_id, prompt, material: run_task(
            folder, task_id, prompt, _budget_source(prompt, material, budget), max_input_bytes=budget)
    round_number = current_round(manifest)["number"]
    if round_number > 1:
        base_execute = execute
        def execute(folder, task_id, prompt, material):
            return base_execute(folder, f"{task_id}-r{round_number:04d}", prompt, material)
    windows = source_windows(utterances, max_bytes=int(
        (manifest.get("isolatedTopics") or {}).get("sourceWindowBytes", 16000)))
    evidence_first = evidence_first_review(manifest["isolatedTopics"])
    generation_prompt = EVIDENCE_FIRST_GENERATION if evidence_first else INSTRUCTIONS
    if not evidence_first and five_dimension_review(manifest["isolatedTopics"]):
        generation_prompt += "\n本阶段只选正文边界，hook 一律返回 null。片头高光由审核通过后的会话处理。"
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
        receipt = execute(directory, f"topics-{number:04d}", generation_prompt,
            {"batchId": batch_id, "accounts": profile["accounts"],
             "fixedTags": profile["fixedTagsByAccount"], **story_material,
             "source": source_rows(utterances, start, end)})
        sessions.append(receipt["sessionId"])
        result = receipt["result"]
        raw = result.get("proposals")
        if not isinstance(raw, list) or (not raw and not str(result.get("noCandidatesReason") or "").strip()):
            raise IsolatedAgentError("选题窗口必须返回候选或明确的无候选原因")
        def validate_item(item):
            if not isinstance(item, dict):
                raise TopicProposalError("窗口候选必须是对象")
            first, last = item.get("startUtteranceIndex"), item.get("endUtteranceIndex")
            if type(first) is not int or type(last) is not int or not start <= first <= last <= end:
                raise TopicProposalError("窗口候选的 U 编号无效或越过实际提供的原文")
            if evidence_first and item.get("hook") is not None:
                raise TopicProposalError("正文选题阶段 hook 必须为 null")
            # Numbering is assigned globally after the windows are merged.
            validate_topic_payload({"batchId": batch_id, "sourceFingerprint": task["sourceFingerprint"],
                                    "proposals": [{**item, "topicIndex": 1}]}, utterances,
                                   batch_id=batch_id, fingerprint=task["sourceFingerprint"], profile=profile)

        def reject_candidate(position, candidate, reason, session_id, validation_error, constraint):
            generation_rejections.append({"window": number, "position": position,
                "candidate": candidate, "decision": "不要", "reason": reason,
                "validationError": validation_error, "sessionId": session_id, "constraint": constraint})
            write_json(directory / "generation-rejections.json", {"batchId": batch_id,
                "items": generation_rejections})

        remaining = []
        violations = {}
        for position, item in enumerate(raw, 1):
            try:
                validate_item(item)
            except TopicDurationError as error:
                reject_candidate(position, item, str(error), receipt["sessionId"], str(error),
                                 "generation-duration")
                continue
            except TopicProposalError as error:
                violations[len(remaining)] = str(error)
            remaining.append((position, item))
        raw = [item for _, item in remaining]
        if violations:
            # Keep the original receipt and use corrected output only for invalid positions.
            fix_prompt = generation_prompt + (
                "\n按原顺序保留所有候选，只修正列出的违规项。时间单位是毫秒，hook实际时长必须<=5000，否则改null。"
                "保留每条候选的正文起止U编号。")
            fix_material = {"batchId": batch_id, "accounts": profile["accounts"],
                 "source": source_rows(utterances, start, end), **story_material,
                 "previousResult": {**result, "proposals": raw},
                 "validationErrors": [{"position": index + 1, "error": error}
                                      for index, error in violations.items()]}
            from .isolated_agent import input_bytes
            if input_bytes(fix_prompt, fix_material) > int(manifest["isolatedTopics"].get("requestBytes", 24000)):
                corrected = list(raw)
                for index, error in violations.items():
                    single = execute(directory, f"topics-{number:04d}-schema2-v2-item-{index+1}",
                        fix_prompt + "本次只提供一条违规候选，只返回这一条。", {
                        **fix_material, "previousResult": {"proposals": [raw[index]]},
                        "validationErrors": [{"position": 1, "error": error}]})
                    sessions.append(single["sessionId"])
                    items = single["result"].get("proposals")
                    if isinstance(items, list) and len(items) == 1:
                        corrected[index] = items[0]
            else:
                fixed = execute(directory, f"topics-{number:04d}-schema2-v2", fix_prompt, fix_material)
                sessions.append(fixed["sessionId"])
                corrected = fixed["result"].get("proposals")
            if not isinstance(corrected, list) or len(corrected) != len(raw):
                # A dropped item makes positional mapping unsafe. Revisit only
                # the original violations through the point repair path.
                corrected = raw
            for index, original_error in violations.items():
                position, original = remaining[index]
                item = corrected[index]
                try:
                    validate_item(item)
                except TopicDurationError as error:
                    reject_candidate(position, original, str(error), fixed["sessionId"],
                                     original_error, "generation-duration")
                    raw[index] = None
                except TopicProposalError as remaining_error:
                    final_fix = execute(directory, f"topics-{number:04d}-point-{position:04d}", generation_prompt +
                        "\n这是指定候选最后一次结构纠错，只返回这一条候选的proposals数组。"
                        "只修正校验指出的字段。无法修复时返回空proposals，在noCandidatesReason写明原因。",
                        {"batchId": batch_id, "accounts": profile["accounts"],
                         "source": source_rows(utterances, start, end), "targetPosition": position,
                         "originalCandidate": original, "previousCandidate": item,
                         "validationError": str(remaining_error)})
                    sessions.append(final_fix["sessionId"])
                    replacements = final_fix["result"].get("proposals")
                    reason = final_fix["result"].get("noCandidatesReason")
                    constraint = "generation-duration-or-completeness"
                    if isinstance(replacements, list) and len(replacements) == 1:
                        try:
                            validate_item(replacements[0])
                        except TopicDurationError as error:
                            reason = str(error)
                            constraint = "generation-duration"
                        except TopicProposalError as error:
                            reason = str(error)
                            constraint = "generation-schema"
                        else:
                            raw[index] = replacements[0]
                            continue
                    elif replacements != [] or not isinstance(reason, str) or not reason.strip():
                        reason = "定点结构纠错未返回一条合法候选或明确的拒收原因"
                        constraint = "generation-schema"
                    reject_candidate(position, original, reason, final_fix["sessionId"],
                                     original_error, constraint)
                    raw[index] = None
                else:
                    raw[index] = item
            raw = [item for item in raw if item is not None]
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
        fingerprint=source_fingerprint(utterances), profile=profile, allow_empty=True)
    audit = {"version": 1, "batchId": batch_id, "topicRoundKey": task["topicRoundKey"],
             "sourceFingerprint": task["sourceFingerprint"],
             "candidatesFingerprint": fingerprint(checked), "generationSessionIds": sessions,
             "coverage": coverage, "generationRejectionCount": len(generation_rejections),
             "minDurationSeconds": task["policy"]["duration"]["minSeconds"]}
    write_json(directory / "generation-rejections.json", {"batchId": batch_id,
        "items": generation_rejections})
    write_json(directory / "topic-proposals.json", payload)
    write_json(directory / AUDIT_JSON, audit)
    return apply_proposals(batch_id, allow_empty=True)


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
