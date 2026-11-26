"""Resolve saved ASR differences into evidenced corrections or genuine doubts."""
from __future__ import annotations

import copy
from pathlib import Path
import re

from .core.utils import is_punct, read_json
from .isolated_agent import fingerprint, run_task
from .publish_text_policy import rewrite_generated_text
from .ip_profiles import all_ip_names
from .subtitle_reader import align_content, analyze_inline_edit, parse_approved_content
from .topic_agent import source_fingerprint

INSTRUCTIONS = """处理直播字幕的二次识别差异，目标是直接修正确定的错字，人工只核听真正无法确认的词。
current是当前字幕，issues是已发现的差异及独立音频转写证据。第二次ASR也可能错。
结合完整片段上下文和音频转写，明确的同音字、术语、固定搭配、语法字可直接修正，
例如产品先→产品线、老带薪→老带新。不要仅因为两份ASR不同就留待人工。
correctedDisplayTerms为已批准的展示词对，保留原稿中的批准写法，不把拼音、Ta等展示形式当错字。
这份词表是用户已确认的规则，ji、gong、脉lun、占xing、xx等批准写法不需要再次获得音频字形证明。
明确命中词对时按词表修正；不要以“拼音未批准”“无法确定同音字”为由再次转人工。
不改变观点、数字、否定关系，不删除口吃或重复，不补回人工删除内容。
学员、来访者、助教、评论区昵称等能确定为人物称呼的姓名统一写xx，不查姓名字形、不要求人工确认。
只替换姓名本身，保留称谓和其余原话；固定老师/IP称呼仍按词表保留。
姓名匿名提案使用evidenceType:"person_name"、after:"xx"，并给出current中的真实contextQuote。
独立确认者只判断该片段是否确为姓名，不确认姓名用字；不能确认是姓名还是衔接词时仍留unresolved。
含糊专名、数字语义或多种解释无法确认时保留unresolved。
corrections只提交高置信度修正，每项before必须是current对应U句内唯一的连续原话，
并与所引用issueIds的originalQuote相包含。优先只改有错字的最小词，保留其余口语和展示写法。
例如“老带薪Ta的转化率”只改“老带薪”为“老带新”，不要因Ta或数字4与原音中的它、四格式不同而转人工。
after必须能见于所引用问题的audioEvidence.text，允许标点、空格、英文大小写及单个数字的等价写法。
若二次ASR仍写错字，但依据语法、固定搭配或上下文能唯一确定，可提交evidenceType:"context"，
同时给出current中逐字存在的contextQuote和具体reason。程序会用另一个独立会话确认后才应用。
不要仅因二次转写没出现正确字形，就把“热得要死”“办沙龙”“临时多出来”等明确词义交给人工。
上下文明确指向标准术语或惯用品牌名时可确认其字形；真实听不清或多义情形仍留unresolved。
程序会应用已批准的展示词对，原稿正确的数字和拼音形式应保持。
同句重复或嵌套问题可合并一项修正并引用多个issueIds，修正范围之间不得重叠。
before必要时多取上下文来唯一定位。保持时间标签和当前口语重复。
原稿已经正确、第二次ASR误识、已被人工修好、重复问题已由另一修正覆盖或属于批准写法的差异放retained。
没有词表规定时保留原数字写法；词表已明确规定的得8级→得八ji等必须遵循批准目标。
所有issueId从0开始，每个恰好出现在corrections、retained、unresolved之一。
只返回JSON：{"corrections":[{"issueIds":[编号],"utteranceIndex":U编号,
"before":"唯一原话","after":"确定的正确写法","confidence":"high","reason":"确认依据"}],
"retained":[{"issueId":编号,"reason":"原稿正确或已处理的依据"}],
"unresolved":[{"issueId":编号,"reason":"具体哪里仍无法确认"}]}。"""
CONTEXT_VERIFICATION = """独立判断这些字幕字词能否自动修正。current是完整当前稿，secondary是音频二次转写。
你看不到提案者的理由。逐项独立核对before/after与完整语境。
ASR也会把同音字写错，不要求正确字形已经出现在二次转写中。
语法、固定搭配、明确的行业术语或唯一指向的惯用品牌名可据上下文确认。
例如直播组织活动的“半沙龙”应写“办沙龙”，“热的要死”应写“热得要死”。
不要更改原有观点、数字值、否定关系、口误事实、重复发声或批准展示写法。
correctedDisplayTerms是用户已批准规则；其中拼音、xx及数字形式不能因音频写成汉字而被否决。
evidenceType为person_name时，用户已决定人物称呼统一匿名xx：只核实before确为学员、来访者、助教或昵称。
不需要知道姓名正确字形，不要求姓名名单。固定老师/IP称呼不能匿名；片段可能是衔接词时不批准。
真实听不清、不能确定是人物称呼、多个意思均成立时不能自动修正，说明具体不确定之处。
sourceIssueQuotes是原问题范围。最小词修正后，原问题剩余文字也必须已经明确正确；
若仍有无法识别的残留，不要把整项问题当成已解决，留待核听。
只返回JSON：{"approved":[可确认的correctionId],
"unresolved":[{"correctionId":不能确认的编号,"reason":"具体原因"}]}。
每个correctionId恰好出现一次，不能遗漏或重复。"""
SCHEMA_REPAIR = """修正具体结构错误，保持其他已确认项。
若同一句before出现多次，且这些位置都属于同一确定错词，可以增加allOccurrences:true，
程序会逐处替换并保留原有重复。否则扩取上下文唯一定位。
同句嵌套、重复问题应合并issueIds；不要将相同问题重复分配。"""
RULES_FP = fingerprint({"instructions": INSTRUCTIONS, "schemaRepair": SCHEMA_REPAIR,
                        "contextVerification": CONTEXT_VERIFICATION, "validationVersion": 3})


class ResolutionError(ValueError):
    pass


def _spoken_key(text):
    digits = str.maketrans({"零": "0", "〇": "0", "一": "1", "二": "2", "两": "2", "三": "3",
                           "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"})
    return "".join(char for char in text if not is_punct(char)).casefold().translate(digits)


def _approved_issue(issue_id, issue, lines, lexicon):
    """Resolve only a whole approved word; a known substring cannot clear a sentence."""
    index, before = issue["utteranceIndex"], issue["originalQuote"]
    if index not in lines or lines[index]["approvedText"].count(before) != 1:
        return None
    targets = set(lexicon.known.values()) | {"xx"}
    # A lexicon controls spelling, not the value of a number or the meaning.
    # Require the quoted independent evidence to agree after the same policy.
    expected = lexicon.known.get(before, before)
    evidence = issue.get("secondaryQuote", issue.get("audioEvidence", {}).get("text", ""))
    normalized_evidence = rewrite_generated_text(evidence, lexicon)[0]
    if expected != "xx" and _spoken_key(expected) not in _spoken_key(normalized_evidence):
        return None
    if before in targets and before not in lexicon.known:
        return {"retained": {"issueId": issue_id, "reason": "原词是已批准展示写法，无需再次核听字形"}}
    after = lexicon.known.get(before)
    if not after:
        return None
    if after == before:
        return {"retained": {"issueId": issue_id, "reason": "原词是词表批准的保护词"}}
    start = lines[index]["approvedText"].index(before)
    return {"patch": {"issueIds": [issue_id], "utteranceIndex": index,
                      "before": before, "after": after, "start": start, "end": start + len(before),
                      "confidence": "high", "reason": "按用户已确认词表直接修正，不再核听同音字形",
                      "evidenceType": "approved_lexicon", "lexiconFingerprint": lexicon.fingerprint,
                      "requiresContextVerification": False}}


def _validated(result, issues, lines, lexicon):
    if not isinstance(result, dict) or any(not isinstance(result.get(key), list)
                                          for key in ("corrections", "retained", "unresolved")):
        raise ResolutionError("缺少corrections、retained或unresolved数组")
    covered, patches, retained, unresolved = [], [], [], []
    for group in result["corrections"]:
        ids = group.get("issueIds") if isinstance(group, dict) else None
        if (not isinstance(ids, list) or not ids or any(type(i) is not int or not 0 <= i < len(issues) for i in ids)
                or group.get("confidence") != "high"):
            raise ResolutionError("自动修正的问题编号或置信度无效")
        index = group.get("utteranceIndex")
        if type(index) is not int or any(issues[i]["utteranceIndex"] != index for i in ids):
            raise ResolutionError("自动修正与原句编号不一致")
        if index not in lines or all(issues[i]["originalQuote"] not in lines[index]["approvedText"] for i in ids):
            covered.extend(ids)
            retained.extend({"issueId": i, "reason": "原位置已被人工修改或删除，保留当前稿"} for i in ids)
            continue
        if any(not isinstance(group.get(key), str) or not group[key].strip() for key in ("before", "after", "reason")):
            raise ResolutionError("自动修正缺少原词、正确词或确认理由")
        before, raw_after = group["before"], group["after"]
        text = lines[index]["approvedText"]
        if (not text.count(before) or (text.count(before) > 1 and group.get("allOccurrences") is not True)
                or any(issues[i]["originalQuote"] not in before and before not in issues[i]["originalQuote"] for i in ids)):
            raise ResolutionError("原词必须唯一定位并覆盖引用的疑点；重复问题请合并并扩取上下文")
        evidence = [issues[i].get("audioEvidence", {}).get("text", "") for i in ids]
        context = group.get("contextQuote", "")
        fixed_names = {name.removesuffix("老师") for name in all_ip_names()}
        fixed_names.update(value.removesuffix("老师") for value in lexicon.known.values()
                           if value.endswith("老师"))
        if group.get("evidenceType") == "person_name" and (
                raw_after != "xx" or any(name in before for name in fixed_names)):
            raise ResolutionError("姓名匿名只能替换为xx，不能改动固定老师/IP称呼")
        has_context = (group.get("evidenceType") in {"context", "person_name"} and isinstance(context, str)
                       and len(context.strip()) >= 4
                       and context in "\n".join(part["approvedText"] for part in lines.values()))
        # Compare both sides using the same approved display vocabulary. The
        # proposer may already use Ta or a pinyin spelling while ASR uses Hanzi.
        after, _ = rewrite_generated_text(raw_after, lexicon)
        if not any(_spoken_key(after) in _spoken_key(rewrite_generated_text(quote, lexicon)[0])
                   for quote in evidence) and not has_context:
            covered.extend(ids)
            unresolved.extend({"issueId": i, "reason": "二次识别也未能确认建议写法，需核听"} for i in ids)
            continue
        suggestions = [rewrite_generated_text(issues[i]["suggestion"], lexicon)[0] for i in ids]
        if not has_context and any(suggestion and (_spoken_key(suggestion) not in _spoken_key(after)
                              and _spoken_key(after) not in _spoken_key(suggestion)) for suggestion in suggestions):
            covered.extend(ids)
            unresolved.extend({"issueId": i, "reason": "两轮核对的建议存在分歧，需要核听"} for i in ids)
            continue
        if len(suggestions) == 1 and _spoken_key(suggestions[0]) == _spoken_key(after):
            after = suggestions[0]
        covered.extend(ids)
        if after == before:
            retained.extend({"issueId": i, "reason": "当前稿已经是批准的展示写法"} for i in ids)
            continue
        for match in re.finditer(re.escape(before), text):
            patches.append({**group, "after": after, "start": match.start(), "end": match.end(),
                            "requiresContextVerification": has_context})
    for name, target in (("retained", retained), ("unresolved", unresolved)):
        for decision in result[name]:
            index = decision.get("issueId") if isinstance(decision, dict) else None
            if (type(index) is not int or not 0 <= index < len(issues)
                    or not isinstance(decision.get("reason"), str) or not decision["reason"].strip()):
                raise ResolutionError("每个保留或待核听项都必须有有效编号和理由")
            covered.append(index)
            if name == "unresolved" and (issues[index]["utteranceIndex"] not in lines or
                    issues[index]["originalQuote"] not in lines[issues[index]["utteranceIndex"]]["approvedText"]):
                retained.append({"issueId": index, "reason": "原位置已被人工修改或删除，保留当前稿"})
            else:
                approved = _approved_issue(index, issues[index], lines, lexicon)
                if approved and "patch" in approved:
                    patches.append(approved["patch"])
                elif approved:
                    retained.append(approved["retained"])
                else:
                    target.append(decision)
    if sorted(covered) != list(range(len(issues))):
        raise ResolutionError("每个疑点必须恰好分配一次，不能遗漏或重复")
    for index in lines:
        scoped = sorted((patch for patch in patches if patch["utteranceIndex"] == index), key=lambda p: (p["start"], -p["end"]))
        kept = []
        for small in scoped:
            if not kept or kept[-1]["end"] <= small["start"]:
                kept.append(small)
                continue
            big = kept[-1]
            offset = small["start"] - big["start"]
            if (big["start"] == small["start"] and big["end"] == small["end"]
                    and big["after"] == small["after"]):
                big["issueIds"] = sorted(set(big["issueIds"]) | set(small["issueIds"]))
                patches.remove(small)
            elif (offset >= 0 and big["end"] >= small["end"]
                    and len(big["before"]) == len(big["after"])
                    and big["after"][offset:offset + len(small["before"])] == small["after"]):
                big["issueIds"] = sorted(set(big["issueIds"]) | set(small["issueIds"]))
                patches.remove(small)
            else:
                raise ResolutionError("同句自动修正范围重叠，请合并处理")
    return patches, retained, unresolved


def _verify_context(directory, task, material, patches, execute, producer_session):
    pending = [patch for patch in patches if patch["requiresContextVerification"]]
    if not pending:
        return patches, []
    proposed = [{"correctionId": i, **{key: patch[key] for key in ("utteranceIndex", "before", "after", "start", "end")},
                 "evidenceType": patch.get("evidenceType", "context"),
                 "sourceIssueQuotes": [material["issues"][number]["originalQuote"] for number in patch["issueIds"]]}
                for i, patch in enumerate(pending)]
    evidence = {"current": material["current"], "proposedCorrections": proposed,
                "secondary": [issue["audioEvidence"] for issue in material["issues"]],
                "correctedDisplayTerms": material["correctedDisplayTerms"]}
    receipt = execute(directory, task + "-verify", CONTEXT_VERIFICATION, evidence)
    result = receipt["result"]
    approved, unresolved = result.get("approved"), result.get("unresolved")
    if (not isinstance(approved, list) or not isinstance(unresolved, list)
            or any(type(i) is not int for i in approved)
            or any(not isinstance(entry, dict) or type(entry.get("correctionId")) is not int
                   or not isinstance(entry.get("reason"), str) or not entry["reason"].strip() for entry in unresolved)
            or sorted(approved + [entry["correctionId"] for entry in unresolved]) != list(range(len(pending)))
            or receipt["sessionId"] == producer_session):
        raise ResolutionError("独立确认缺项、重复或复用了提案会话")
    rejected = {entry["correctionId"]: entry["reason"] for entry in unresolved}
    remaining = []
    for i, patch in enumerate(pending):
        if i in rejected:
            patches.remove(patch)
            remaining.extend({"issueId": number, "reason": rejected[i]} for number in patch["issueIds"])
        else:
            patch["verificationSessionId"] = receipt["sessionId"]
    return patches, remaining


def _highlight(row, candidate, changes):
    content = row.get("highlightContent", "")
    hook = candidate.get("hook")
    if not hook or not content.startswith("["):
        return content
    if "quote" in hook:
        index = hook["startUtteranceIndex"]
        change = changes.get(index)
        if not change:
            return content
        quote = parse_approved_content(content, clip_index=int(row["index"]))[0]["text"]
        start = change["before"].find(quote)
        if start < 0:
            raise ResolutionError("高光短句无法对应自动修正前的字幕")
        end = start + len(quote)
        for patch in sorted(change["patches"], key=lambda p: p["start"], reverse=True):
            if patch["start"] >= end or patch["end"] <= start:
                continue
            if patch["start"] < start or patch["end"] > end:
                raise ResolutionError("修改跨越高光边界，尚不能确认高光中的对应文字")
            quote = quote[:patch["start"] - start] + patch["after"] + quote[patch["end"] - start:]
        return content.split("]", 1)[0] + "] " + quote
    parts = content.splitlines()
    for index, change in changes.items():
        if not hook["startUtteranceIndex"] <= index <= hook["endUtteranceIndex"]:
            continue
        timestamp = change.get("timestamp")
        matches = [number for number, part in enumerate(parts)
                   if part.endswith("] " + change["before"])
                   and (not timestamp or part.startswith(f"[{timestamp}] "))]
        if timestamp and len(matches) != 1:
            raise ResolutionError("高光时间和字幕无法唯一对应修正前的原句")
        for number in matches:
            parts[number] = parts[number].split("]", 1)[0] + "] " + change["after"]
    return "\n".join(parts)


def resolve_report(directory: Path, report: dict, rows: list, utterances: list,
                   review: dict, lexicon, execute, *, skip_indexes=frozenset()) -> None:
    """Apply only validated, evidence-backed edits to the supplied row copies."""
    candidates = {item["topicIndex"]: item["effectiveCandidate"] for item in review["items"]}
    by_index = {int(row["index"]): row for row in rows}
    history = report.setdefault("autoCorrectionHistory", [])
    if execute is run_task:
        from .core.job import read_manifest
        budget = int((read_manifest(report["batchId"]).get("isolatedTopics") or {}).get("requestBytes", 24000))
        execute = lambda folder, task, prompt, material: run_task(folder, task, prompt, material, max_input_bytes=budget)
    for item in report["items"]:
        if item["status"] != "complete" or item["index"] in skip_indexes:
            continue
        index, row = item["index"], by_index[item["index"]]
        already_resolved = bool(report.get("resolutionRulesFingerprint") and row["content"] == item.get("afterContent"))
        prior_corrections = copy.deepcopy(item.get("automaticCorrections", [])) if already_resolved else []
        for patch in prior_corrections:
            patch.setdefault("resolutionSessionId", item.get("resolutionSessionId"))
        issues = copy.deepcopy(item["issues"] if already_resolved else item.get("discoveredIssues", item["issues"]))
        item.setdefault("discoveredIssues", copy.deepcopy(issues))
        item["beforeContent"] = row["content"]
        item["beforeHighlightContent"] = row.get("highlightContent", "")
        item["automaticCorrections"] = prior_corrections
        if not issues:
            item["afterContent"] = row["content"]
            continue
        if all(issue.get("audioEvidence", {}).get("silenceConfirmed") for issue in issues):
            item["afterContent"] = row["content"]
            continue
        print(f"[字幕自动修正] D{index}，核对{len(issues)}项差异", flush=True)
        candidate = candidates[index]
        aligned = align_content(parse_approved_content(row["content"], clip_index=index), utterances,
            start=candidate["startUtteranceIndex"], end=candidate["endUtteranceIndex"], clip_index=index)
        lines = {part["utteranceIndex"]: part for part in aligned}
        relevant = row["content"] + "".join(issue.get("audioEvidence", {}).get("text", "") for issue in issues)
        material = {"current": [{"index": number, "text": part["approvedText"]} for number, part in lines.items()],
                    "issues": [{"issueId": i, **issue} for i, issue in enumerate(issues)],
                    "correctedDisplayTerms": {a: b for a, b in lexicon.known.items() if a in relevant or b in relevant}}
        task = "subtitle-resolve-" + fingerprint(material)[:32]
        receipt = execute(directory, task, INSTRUCTIONS, material)
        try:
            patches, retained, unresolved = _validated(receipt["result"], issues, lines, lexicon)
        except ResolutionError as error:
            receipt = execute(directory, task + "-schema2", INSTRUCTIONS + "\n" + SCHEMA_REPAIR,
                {**material, "previousResult": receipt["result"], "validationError": str(error)})
            patches, retained, unresolved = _validated(receipt["result"], issues, lines, lexicon)
        patches, context_unresolved = _verify_context(directory, task, material, patches, execute, receipt["sessionId"])
        unresolved.extend(context_unresolved)
        changes = {}
        for number, part in lines.items():
            scoped = [patch for patch in patches if patch["utteranceIndex"] == number]
            if not scoped:
                continue
            before = part["approvedText"]
            after = before
            for patch in sorted(scoped, key=lambda p: p["start"], reverse=True):
                after = after[:patch["start"]] + patch["after"] + after[patch["end"]:]
            old_edit = analyze_inline_edit(utterances[number], before, clip_index=index, utterance_index=number)
            new_edit = analyze_inline_edit(utterances[number], after, clip_index=index, utterance_index=number)
            if old_edit["removals"] != new_edit["removals"]:
                unresolved.extend({"issueId": i, "reason": "两次识别的文字增删关系仍不确定，需要核听"}
                                  for patch in scoped for i in patch["issueIds"])
                continue
            changes[number] = {"utteranceIndex": number, "before": before, "after": after,
                               "patches": scoped, "lineNo": part["lineNo"]}
        try:
            highlight = _highlight(row, candidate, changes)
        except ResolutionError:
            hook_index = candidate["hook"]["startUtteranceIndex"]
            change = changes.pop(hook_index, None)
            if change:
                unresolved.extend({"issueId": i, "reason": "高光边界中的发声对应尚不能确定，需要核听"}
                                  for patch in change["patches"] for i in patch["issueIds"])
            highlight = _highlight(row, candidate, changes)
        content = row["content"].splitlines()
        for change in changes.values():
            line = content[change["lineNo"] - 1]
            content[change["lineNo"] - 1] = line.split("]", 1)[0] + "] " + change["after"]
            for patch in change["patches"]:
                patch["resolutionSessionId"] = receipt["sessionId"]
            item["automaticCorrections"].extend(change["patches"])
        row["content"] = "\n".join(content)
        if "highlightContent" in row:
            row["highlightContent"] = highlight
        pending_by_id = {entry["issueId"]: entry["reason"] for entry in unresolved}
        item["issues"] = [{**issues[number], "reason": reason} for number, reason in pending_by_id.items()]
        item["retainedIssues"] = [*item.get("retainedIssues", []), *retained] if already_resolved else retained
        item["afterContent"] = row["content"]
        item["afterHighlightContent"] = row.get("highlightContent", "")
        item["resolutionSessionId"] = receipt["sessionId"]
        if changes:
            history.append({"index": index, "correctedLines": list(changes.values()),
                            "beforeHighlightContent": item["beforeHighlightContent"],
                            "afterHighlightContent": item["afterHighlightContent"]})
    report["resolutionRulesFingerprint"] = RULES_FP


def approved_highlight(batch_id, row, checked, utterances):
    """Recover a precise audited hook after a verified subtitle-only correction."""
    from .core.job import job_dir
    path = job_dir(batch_id) / "subtitle-recheck-report.json"
    if not path.exists():
        return None
    report = read_json(path)
    if report.get("semanticFingerprint") != source_fingerprint(utterances):
        return None
    from .clip_hooks import highlight_text
    reachable = {highlight_text(checked, utterances)}
    history = report.get("autoCorrectionHistory", [])
    for entry in history:
        if entry["index"] == int(row["index"]) and entry["beforeHighlightContent"] in reachable:
            reachable.add(entry["afterHighlightContent"])
    if row.get("highlightContent") not in reachable:
        return None
    for entry in reversed(history):
        if entry["index"] != int(row["index"]) or row.get("highlightContent") != entry["afterHighlightContent"]:
            continue
        for line in entry["correctedLines"]:
            if line["utteranceIndex"] == checked["startUtteranceIndex"]:
                return {"bodyText": line["after"], "highlightContent": entry["afterHighlightContent"]}
    return None
