#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本地语义选题 Agent 的任务包与安全应用器。

选题 Agent 只负责内容价值和语义边界，不生成标题、不写飞书：

  prepare(corrected) -> topic-task / empty proposals
  local Agent review  -> topic-proposals
  apply              -> topic-candidates / stage=topic_candidates

标题由 title_agent 在下一阶段生成。这样两个 Agent 职责独立，但用户只会在
title_agent 完成后看到包含标题和全文的完整飞书选题。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import uuid
from pathlib import Path

from .config import ensure_utf8_stdout
from .core.asr_surface import (
    AsrSurfaceQualityError,
    require_clean_asr_surface,
)
from .core.chinese import contains_emoji, is_simplified_or_protected
from .core.job import advance_stage, job_dir, read_manifest, update_manifest
from .core.utils import is_punct, ms_to_clock, read_json, write_json
from .ip_profiles import profile_from_manifest
from .topic_rounds import current_round, require_current_round
from .topic_editorial_policy import UNIT_RULES


TASK_JSON = "topic-task.json"
TASK_MD = "topic-task.md"
PROPOSALS_JSON = "topic-proposals.json"
CANDIDATES_JSON = "topic-candidates.json"
REVIEW_MD = "选题候选审阅稿.md"
LEGACY_MIN_DURATION_S = 40.0
MIN_DURATION_S = 60.0
MAX_DURATION_S = 360.0
DURATION_RANGE = f"{MIN_DURATION_S:g}~{MAX_DURATION_S:g} 秒"
DURATION_POLICY = f"{MIN_DURATION_S:g}秒是下限而非目标。按一个问题自然讲完所需的表达确定边界，不偏好短片或设长短比例；整体超过6分钟时沿自然子问题或独立案例拆分。"
COUNT_POLICY = "按素材实际内容产出，不设固定条数、最低配额或按时长折算的配额；不得凑数"
CLIP_EXCERPT_REVIEW_RULES = (
    "本任务评估现场直播或课程的短视频切片。以当前片段能否吸引目标观众并讲清一个有价值的意思判断。"
    "允许保留整套方法的介绍、部分步骤、课程预告和购买引导，完整学习可由课程承接。"
    "讲者提到四步、三个原因或整套方案，只讲其中一部分可以成立，不能仅因其余步骤未展开判不完整。"
    "根据已讲出的判断、案例、体验、具体步骤或课程选择信息评估观看收获，结合好奇和继续了解的动机评估吸引力。"
    "关键指代、因果、条件或当前分点的必要解释被截断，导致已讲内容难以理解或改变原意时，才判语义不完整。"
    "只做空泛承诺、缺少具体内容或与目标观众缺乏关系时，应指出相应观看维度的不足。"
)
SEMANTIC_COMPLETENESS_RULES = [
    "开头脱离前文也能理解，不从悬空指代或半句话开始",
    "开头不得是口头重启或前一句的重复复述；发现相邻复述必须人工判断边界",
    "中间包含观点展开、论据、方法、具体课程信息或故事进展，保留理解当前分点所需的表达",
    "先识别完整故事或完整论述的范围，保留理解所需的背景、展开、结果和收束；符合时长范围的完整故事应按实际需要保留",
    "完整性以一个问题、论述、案例或互动的自然范围为单位；先保留有价值的完整展开，同一问题默认只交付一个版本",
    "整体之外另留短片，须有不同具体问题或独立案例及额外发布价值；不能仅凭分点可独立理解而重复拆条",
    "单点或组合若依赖被省略的案例、定义、前提或指代，必须补入连续上下文，否则不选",
    CLIP_EXCERPT_REVIEW_RULES,
    "不得因省略关键条件、否定、转折或限定范围而改变老师原意；结尾不带下一话题的无效尾巴",
    "不枚举结论加1、加1和2、加1和2和3等嵌套版本；必要分点共同完成同一解释时保留完整版本",
    "completenessReason 必须说明回答的问题、自然起止及必要展开；另留局部版本还须说明比整体新增什么发布价值",
    UNIT_RULES,
    DURATION_POLICY,
    f"不得为了凑{MIN_DURATION_S:g}秒拼接无关句子，也不得为了卡6分钟截断关键背景、转折或结论",
]
OVERLAP_POLICY = (
    "完全相同的范围禁止重复；覆盖较短片段达到60%仅触发差异说明，不能单凭重叠淘汰。"
    "同一问题默认只留一个版本；整体与局部仅在回答不同具体问题或形成独立案例且有额外发布价值时并存。"
    "后提交的重叠候选必须填写 overlapReason，指出比哪些候选新增什么发布价值；"
    "仅能独立理解、换受众标签或标题、加减后续分点不算新选题")
MIN_HOOK_BODY_OFFSET_MS = 5000
MAX_HOOK_DURATION_MS = 5000
ACCOUNTS = ("研究院星座号", "商学院商业号")
ACCOUNT_FIXED_TAGS = {
    "研究院星座号": ("陈安逸", "星图深处", "十二星座"),
    "商学院商业号": ("陈安逸", "星图深处", "疗愈商业"),
}
AI_TAG_BLOCKED_TERMS = ("佛学",)
WEAK_OPENING_UTTERANCES = {
    "啊", "嗯", "呃", "哦", "好", "好的", "对", "对的", "是", "是的",
    "对吧", "是吧", "好吧", "呵", "呵呵", "哈哈",
}


class TopicProposalError(ValueError):
    pass


class TopicDurationError(TopicProposalError):
    pass


def _surface_quality_or_exit(utterances: list[dict]) -> dict:
    try:
        return require_clean_asr_surface(utterances)
    except AsrSurfaceQualityError as ex:
        raise SystemExit(
            f"选题已停止：{ex}。请先重新执行转录表面规范化，"
            "不得把异常标点原样带入选题和飞书。") from None


def source_fingerprint(utterances: list) -> str:
    stable = [{
        "index": index,
        "start": row["start_time"],
        "end": row["end_time"],
        "text": row["text"],
    } for index, row in enumerate(utterances)]
    raw = json.dumps(stable, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _content_lines(utterances: list, start: int, end: int) -> list[str]:
    return [
        f"[{ms_to_clock(row['start_time'], with_ms=False)}] {row['text']}"
        for row in utterances[start:end + 1]
    ]


def _clip_text(utterances: list, start: int, end: int) -> str:
    return "".join(row["text"] for row in utterances[start:end + 1])


def _duration_s(utterances: list, start: int, end: int) -> float:
    return (utterances[end]["end_time"] - utterances[start]["start_time"]) / 1000


def _normalize_text(value, field: str, minimum: int = 1) -> str:
    text = str(value or "").strip()
    if len(text) < minimum:
        raise TopicProposalError(f"{field} 不能为空或过短")
    if not is_simplified_or_protected(text):
        raise TopicProposalError(f"{field} 必须为简体中文")
    return text


def _normalize_accounts(value, profile: dict | None = None) -> list[str]:
    allowed = tuple((profile or {}).get("accounts") or ACCOUNTS)
    strategy = str((profile or {}).get("accountStrategy") or "select_one")
    if strategy == "fixed":
        fixed = allowed[0]
        if value in (None, [], ""):
            return [fixed]
        if not isinstance(value, list) or value != [fixed]:
            raise TopicProposalError(f"当前 IP 的发布账号固定为：{fixed}")
        return [fixed]
    if not isinstance(value, list):
        raise TopicProposalError("account 必须是数组")
    accounts = []
    for raw in value:
        item = str(raw).strip()
        if item not in allowed:
            raise TopicProposalError(f"未知账号：{item}")
        if item not in accounts:
            accounts.append(item)
    if len(accounts) != 1:
        raise TopicProposalError("account 必须且只能包含一个发布账号")
    return accounts


def _normalize_ai_tags(value, account: str,
                       fixed_tags_by_account: dict | None = None) -> list[str]:
    """Normalize the two topic-specific tags; stored without the leading #."""
    if not isinstance(value, list) or len(value) != 2:
        raise TopicProposalError("aiTags 必须恰好包含两个主题Tag")
    fixed_source = fixed_tags_by_account or ACCOUNT_FIXED_TAGS
    fixed = set(fixed_source.get(account) or ())
    result = []
    for raw in value:
        tag = str(raw or "").strip()
        if tag.startswith("#"):
            tag = tag[1:].strip()
        if not tag:
            raise TopicProposalError("aiTags 不能包含空Tag")
        if not 2 <= len(tag) <= 4:
            raise TopicProposalError(f"AI主题Tag必须为2~4字，优先2字：#{tag}")
        if "#" in tag or any(is_punct(char) for char in tag):
            raise TopicProposalError(f"aiTags 不能包含空格、#或标点：{tag}")
        if contains_emoji(tag):
            raise TopicProposalError(f"aiTags 不能包含Emoji：{tag}")
        if not is_simplified_or_protected(tag):
            raise TopicProposalError(f"aiTags 必须为简体中文：{tag}")
        if any(term in tag for term in AI_TAG_BLOCKED_TERMS):
            raise TopicProposalError(f"AI主题Tag包含敏感词，请改用低敏表达：#{tag}")
        if tag in fixed:
            raise TopicProposalError(f"AI主题Tag不能与固定Tag重复：#{tag}")
        if tag in result:
            raise TopicProposalError(f"两个AI主题Tag不能重复：#{tag}")
        result.append(tag)
    return result


def _normalize_keywords(value, clip_text: str) -> list[str]:
    if not isinstance(value, list):
        raise TopicProposalError("keywords 必须是数组")
    result = []
    for raw in value:
        word = str(raw).strip()
        if not 2 <= len(word) <= 12:
            raise TopicProposalError(f"关键词长度必须为 2~12 字：{word}")
        if any(is_punct(char) for char in word):
            raise TopicProposalError(f"关键词不能包含标点：{word}")
        if not is_simplified_or_protected(word):
            raise TopicProposalError(f"关键词必须为简体：{word}")
        if word not in clip_text:
            raise TopicProposalError(f"关键词不在片段原文中：{word}")
        if word not in result:
            result.append(word)
    if not 2 <= len(result) <= 6:
        raise TopicProposalError("keywords 去重后必须为 2~6 个")
    return result


def _editor_keywords(value, clip_text: str) -> list[str]:
    """Optional subtitle emphasis. Never invent replacements after ASR corrections."""
    if not isinstance(value, list):
        return []
    words = []
    for raw in value:
        word = raw.strip() if isinstance(raw, str) else ""
        if not word or word not in clip_text or word in words:
            continue
        # Match the renderer's JavaScript length limit, including surrogate pairs.
        if len(word.encode("utf-16-le")) // 2 <= 20 and not any(is_punct(c) for c in word):
            words.append(word)
    return words


def _editor_hook(value, start, end, utterances):
    from .clip_hooks import HookError, normalize_hook
    if not isinstance(value, dict):
        return None
    try:
        return normalize_hook(value, start, end, utterances)
    except HookError:
        # No valid preview. The original start and end always belong to the body.
        return None


def _normalize_hook(value, start: int, end: int, utterances: list) -> dict | None:
    from .clip_hooks import HookError, normalize_hook
    if value in (None, {}):
        return None
    if not isinstance(value, dict):
        raise TopicProposalError("hook 必须是对象或 null")
    try:
        return normalize_hook({**value, "reason": _normalize_text(value.get("reason"), "hook.reason", 4)},
                              start, end, utterances)
    except HookError as error:
        raise TopicProposalError(str(error)) from None


def _normalize_overlap_reason(value) -> str:
    text = str(value or "").strip()
    if text.rstrip("。.") in {"无", "暂无", "无重叠", "无前序候选", "不适用"}:
        return ""
    return _normalize_text(text, "overlapReason", 8) if text else ""


def _overlap_ratio(a: dict, b: dict, utterances: list) -> float:
    a_start = utterances[a["startUtteranceIndex"]]["start_time"]
    a_end = utterances[a["endUtteranceIndex"]]["end_time"]
    b_start = utterances[b["startUtteranceIndex"]]["start_time"]
    b_end = utterances[b["endUtteranceIndex"]]["end_time"]
    intersection = max(0, min(a_end, b_end) - max(a_start, b_start))
    return intersection / max(1, min(a_end - a_start, b_end - b_start))


def _spoken_key(text: str) -> str:
    return "".join(char for char in str(text or "") if not is_punct(char))


def _validate_opening_quality(topic_index: int, start: int, end: int,
                              utterances: list[dict]) -> None:
    opening = _spoken_key(utterances[start].get("text"))
    if opening in WEAK_OPENING_UTTERANCES:
        raise TopicProposalError(
            f"D{topic_index} 开头只有语气词“{opening}”，请后移到完整表达")
    if start < end:
        following = _spoken_key(utterances[start + 1].get("text"))
        if opening and opening == following:
            raise TopicProposalError(
                f"D{topic_index} 开头连续两句完全重复，请人工判断后移动边界")


def validate_topic_payload(payload: dict, utterances: list, *, batch_id: str,
                           fingerprint: str, target_count: int | None = None,
                           profile: dict | None = None,
                           min_duration_s: float = MIN_DURATION_S,
                           allow_empty: bool = False,
                           whole_source: bool = False, editor: bool = False) -> list[dict]:
    # target_count / payload.targetCount 仅兼容旧调用和任务，不再约束产出数量。
    if payload.get("batchId") != batch_id:
        raise TopicProposalError("batchId 不匹配")
    if payload.get("sourceFingerprint") != fingerprint:
        raise TopicProposalError("转录指纹不匹配，请重新 prepare")
    raw = payload.get("proposals")
    if not isinstance(raw, list):
        raise TopicProposalError("proposals 必须是数组")
    if whole_source and len(raw) != 1:
        raise TopicProposalError("完整口播模式要求每个视频恰好一个选题")
    if not raw:
        reason = str(payload.get("noCandidatesReason") or "").strip()
        if allow_empty and reason:
            return []
        raise TopicProposalError(
            "未发现合格选题，停止并报告素材不足，不得凑数"
            + (f"：{reason}" if reason else "；请填写 noCandidatesReason"))

    validated = []
    seen_ranges = set()
    for position, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise TopicProposalError(f"第 {position} 条必须是对象")
        try:
            topic_index = int(item["topicIndex"])
            start = int(item["startUtteranceIndex"])
            end = int(item["endUtteranceIndex"])
        except (KeyError, TypeError, ValueError):
            raise TopicProposalError(f"第 {position} 条索引字段无效") from None
        if topic_index != position:
            raise TopicProposalError(
                f"topicIndex 必须从 1 连续排列；第 {position} 条得到 {topic_index}")
        if not 0 <= start <= end < len(utterances):
            raise TopicProposalError(f"D{topic_index} 的 U 编号越界或倒置")
        duration = _duration_s(utterances, start, end)
        if whole_source and (start != 0 or end != len(utterances) - 1 or duration <= 0):
            raise TopicProposalError("完整口播选题必须覆盖首句至末句")
        if whole_source and item.get("hook") is not None:
            raise TopicProposalError("完整口播模式沿用原开头，hook 必须为空")
        if not whole_source and (duration < min_duration_s or duration > MAX_DURATION_S):
            raise TopicDurationError(
                f"D{topic_index} 时长 {duration:.3f}s，不在 {min_duration_s:g}~{MAX_DURATION_S:g} 秒范围内")
        if any(key in item for key in ("title", "titleLines", "formulaId")):
            raise TopicProposalError(
                f"第 {position} 条包含标题字段；选题 Agent 禁止生成标题")
        # V3 keeps the editor's continuous source range. The existing draft
        # cleanup pass decides which spoken restarts to keep in context.
        if not editor:
            _validate_opening_quality(topic_index, start, end, utterances)
        pair = (start, end)
        if pair in seen_ranges:
            raise TopicProposalError(f"D{topic_index} 与其他候选范围完全重复")
        seen_ranges.add(pair)
        clip_text = _clip_text(utterances, start, end)
        account = _normalize_accounts(item.get("account"), profile)
        fixed_tags = ((profile or {}).get("fixedTagsByAccount")
                      or ACCOUNT_FIXED_TAGS)
        keywords = _editor_keywords if editor else _normalize_keywords
        hook = _editor_hook if editor else _normalize_hook
        result = {
            "topicIndex": topic_index,
            "startUtteranceIndex": start,
            "endUtteranceIndex": end,
            "startTime": utterances[start]["start_time"],
            "endTime": utterances[end]["end_time"],
            "durationMs": utterances[end]["end_time"] - utterances[start]["start_time"],
            "coreViewpoint": _normalize_text(
                item.get("coreViewpoint"), "coreViewpoint", 6),
            "account": account,
            "aiTags": _normalize_ai_tags(
                item.get("aiTags"), account[0], fixed_tags),
            "keywords": keywords(item.get("keywords"), clip_text),
            "openingReason": _normalize_text(
                item.get("openingReason"), "openingReason", 6),
            "closingReason": _normalize_text(
                item.get("closingReason"), "closingReason", 6),
            "completenessReason": _normalize_text(
                item.get("completenessReason"), "completenessReason", 8),
            "selectionReason": _normalize_text(
                item.get("selectionReason"), "selectionReason", 6),
            "overlapReason": _normalize_overlap_reason(item.get("overlapReason")),
            "hook": hook(item.get("hook"), start, end, utterances),
        }
        for previous in validated:
            ratio = _overlap_ratio(previous, result, utterances)
            if ratio >= 0.60:
                if _spoken_key(previous["coreViewpoint"]) == _spoken_key(result["coreViewpoint"]):
                    raise TopicProposalError(
                        f"D{topic_index} 与 D{previous['topicIndex']} 高度重叠且核心观点相同，"
                        "请选择更完整或更紧凑的一个版本")
                if not result["overlapReason"]:
                    raise TopicProposalError(
                        f"D{topic_index} 与 D{previous['topicIndex']} 重叠 {ratio:.0%}，"
                        "请填写 overlapReason 说明独立内容和观看价值，不能仅换措辞")
        validated.append(result)
    return validated


def prepare_task(batch_id: str, *, target_count: int | None = None,
                 window_size: int = 80) -> dict:
    from .isolated_topics import evidence_first_review

    # 兼容旧命令的 target_count，但不再生成或执行数量配额。
    manifest = read_manifest(batch_id)
    profile = profile_from_manifest(manifest)
    if manifest.get("stage") not in ("corrected", "sanitized"):
        raise SystemExit(
            f"选题 prepare 要求 stage=corrected/sanitized，当前为 {manifest.get('stage')}")
    directory = job_dir(batch_id)
    source = read_json(directory / "semantic-source.json")
    utterances = source["result"]["utterances"]
    surface_quality = _surface_quality_or_exit(utterances)
    fingerprint = source_fingerprint(utterances)
    windows = []
    for start in range(0, len(utterances), window_size):
        end = min(start + window_size, len(utterances))
        windows.append({
            "windowId": f"W{start // window_size + 1:04d}",
            "startIndex": start,
            "endIndex": end - 1,
            "items": [{
                "index": index,
                "startTime": utterances[index]["start_time"],
                "endTime": utterances[index]["end_time"],
                "text": utterances[index]["text"],
                "emotion": utterances[index].get("emotion", "NEUTRAL"),
                "hasApplause": bool(utterances[index].get("has_applause")),
            } for index in range(start, end)],
        })
    topic_policy = manifest.get("isolatedTopics") or {}
    whole_source = topic_policy.get("wholeSource") is True
    evidence_first = evidence_first_review(topic_policy)
    defer_hook = (topic_policy.get("bodyFirstReview") is True
                  and topic_policy.get("fiveDimensionReview") is True
                  and not whole_source)
    task = {
        "version": 2,
        "batchId": batch_id,
        "topicRoundKey": current_round(manifest)["key"],
        "sourceFingerprint": fingerprint,
        "utteranceCount": len(utterances),
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "policy": {
            "ip": {"id": profile["id"], "name": profile["name"]},
            "agentScope": "只判断内容价值和语义边界，不生成标题",
            "duration": {"minSeconds": int(MIN_DURATION_S), "maxSeconds": int(MAX_DURATION_S),
                         "policy": DURATION_POLICY},
            "semanticCompleteness": SEMANTIC_COMPLETENESS_RULES,
            "hook": [
                "可选；只在中后段确有强句时选择连续1~3句",
                "实际时长不得超过5秒；句子虽少但超过5秒也不合格",
                "候选起点不得位于正文前5秒；没有合适高光就填 null",
                "必须逐字来自正文，不得改写或拼接非连续句",
            ],
            "candidateCount": COUNT_POLICY,
            "overlapPolicy": OVERLAP_POLICY,
            "subtitleSurfaceGate": "结构性错误禁止选题，疑似句中错断保留至选题后字幕复核",
            "spokenRepeatReview": "真实口语复述只报告并人工判断，不得自动删字或伪造时间轴",
            "publishingCopy": {
                "account": (
                    f"固定填写 {profile['accounts'][0]}" if
                    profile.get("accountStrategy") == "fixed" else
                    "每条必须且只能选择一个发布账号：" +
                    "、".join(profile["accounts"])),
                "aiTags": "每条恰好填写两个与选题内容相关的主题Tag；每个2~4字、优先2字、避免敏感词；不要填写当前IP配置的固定Tag",
            },
        },
        "surfaceQuality": surface_quality,
        "windows": windows,
    }
    editor = topic_policy.get("editorVersion") == "v3-fast"
    if editor:
        from .fast_topics import EDITOR_PRINCIPLES
        task["policy"].update(semanticCompleteness=[EDITOR_PRINCIPLES],
                              spokenRepeatReview="由剪辑师结合上下文判断口头重复是否影响理解。")
    if defer_hook:
        task["policy"]["hook"] = [
            "本阶段只选正文边界，hook 必须为 null；正文独立审核通过后再处理实际开头和可选高光",
        ]
    if evidence_first:
        task["policy"]["approach"] = "先找具体观众、已兑现收获和原话证据，再定正文起止；正文独立审核直接给通过或淘汰"
        task["policy"]["hook"] = ["正文选题阶段 hook 必须为 null；通过独立审核后再处理高光"]
    if whole_source:
        task["policy"]["duration"] = {"policy": "正文覆盖首句至末句，时长按原文"}
        task["policy"]["candidateCount"] = "每条素材恰好一个选题"
        task["policy"]["semanticCompleteness"] = [
            "正文从首句连续覆盖到末句，保留全部分点、背景、收束及原有结尾",
            "不拆分、不删句、不改写、不重排，时长按原片，不套普通切片60～360秒门槛",
        ]
        task["policy"]["hook"] = ["沿用原开头，hook 必须为 null，不加高光"]
    write_json(directory / TASK_JSON, task)
    write_json(directory / PROPOSALS_JSON, {
        "version": 2,
        "batchId": batch_id,
        "topicRoundKey": current_round(manifest)["key"],
        "sourceFingerprint": fingerprint,
        "noCandidatesReason": "",
        "proposals": [],
    })
    lines = [
        f"# 本地语义选题任务：{batch_id}", "",
        f"- 当前选题轮次：{current_round(manifest)['number']}；topicRoundKey={current_round(manifest)['key']}，必须完整重审素材，不复用旧轮提案。",
        f"- IP：{profile['name']}",
        f"- 数量：{task['policy']['candidateCount']}",
        "- 正文覆盖首句至末句，时长按原文。" if whole_source else f"- 正文时长硬门槛：{DURATION_RANGE}",
        "- 只定内容和边界；禁止生成标题，标题由下一阶段 Agent 完成。",
        *([f"- {task['policy']['approach']}"] if evidence_first else []),
        "- 每条必须说明开头、结尾、语义完整性和入选理由。",
        *(f"- {rule}" for rule in task["policy"]["semanticCompleteness"]),
        f"- 重叠：{OVERLAP_POLICY}",
        "- 没有合格候选时填写 noCandidatesReason 并停止；不得为了让流程继续而凑数。",
        ((f"- 发布账号固定为“{profile['accounts'][0]}”，禁止填写其他账号；"
          if profile.get("accountStrategy") == "fixed" else
          "- 每条只能从这些发布账号中选择一个：“" +
          "、".join(profile["accounts"]) + "”；") +
         "同时填写两个内容相关的 aiTags；每个2~4字、优先2字、避免敏感词，Tag 可不带 #。"), "",
        "- 字幕表面硬门禁已通过：无行首标点、连续异常标点和纯标点句段。",
        f"- 疑似句中错断 {len(surface_quality['suspiciousInternalStops'])} 句，待选题后的字幕复核。",
        "- " + task["policy"]["spokenRepeatReview"] if editor else
        f"- 相邻完全复述待人工复核：{len(surface_quality['exactAdjacentRepeats'])} 处；"
        "不得自动删除真实口语。", "",
        f"- {task['policy']['hook'][0]}" if whole_source or defer_hook or evidence_first else
        "- 高光可为空；如选择，只能取正文第5秒后的连续1~3句，且实际时长不得超过5秒。", "",
    ]
    for window in windows:
        lines += [f"## {window['windowId']} · U{window['startIndex']:04d}-U{window['endIndex']:04d}"]
        for item in window["items"]:
            lines.append(
                f"- [U{item['index']:04d}] "
                f"[{ms_to_clock(item['startTime'], with_ms=False)} - "
                f"{ms_to_clock(item['endTime'], with_ms=False)}] {item['text']}")
        lines.append("")
    (directory / TASK_MD).write_text("\n".join(lines), encoding="utf-8")
    update_manifest(batch_id, artifacts={
        "topicTask": TASK_JSON,
        "topicTaskReview": TASK_MD,
        "topicProposals": PROPOSALS_JSON,
        "topicCountPolicy": "semantic_completeness",
    })
    return task


def _write_candidate_review(batch_id: str, candidates: list, utterances: list) -> None:
    lines = [f"# 语义选题候选：{batch_id}", "", f"候选：{len(candidates)} 条（尚未生成标题）"]
    for item in candidates:
        start, end = item["startUtteranceIndex"], item["endUtteranceIndex"]
        lines += [
            "", f"## D{item['topicIndex']}｜{item['coreViewpoint']}",
            f"- 范围：U{start:04d}-U{end:04d}",
            f"- 时间：{ms_to_clock(item['startTime'], with_ms=False)} - "
            f"{ms_to_clock(item['endTime'], with_ms=False)}",
            f"- 时长：{item['durationMs'] / 1000:.1f} 秒",
            f"- 账号：{'、'.join(item['account'])}",
            f"- AI主题Tag：{' '.join('#' + tag for tag in item['aiTags'])}",
            f"- 开头：{item['openingReason']}",
            f"- 结尾：{item['closingReason']}",
            f"- 完整性：{item['completenessReason']}",
            f"- 入选：{item['selectionReason']}", "",
            f"- 重叠差异：{item.get('overlapReason') or '无高重叠差异说明'}", "",
            *_content_lines(utterances, start, end),
        ]
    (job_dir(batch_id) / REVIEW_MD).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _validated_candidate_report(batch_id: str, manifest: dict,
                                proposals_path: str | None, *, allow_empty: bool = False,
                                whole_source: bool | None = None) -> tuple:
    from .isolated_topics import evidence_first_review

    directory = job_dir(batch_id)
    source = read_json(directory / "semantic-source.json")
    utterances = source["result"]["utterances"]
    _surface_quality_or_exit(utterances)
    fingerprint = source_fingerprint(utterances)
    task = read_json(directory / TASK_JSON)
    if task.get("batchId") != batch_id or task.get("sourceFingerprint") != fingerprint:
        raise SystemExit("选题任务的批次或转录指纹不匹配，请重新 prepare")
    proposal_file = proposals_path or str(directory / PROPOSALS_JSON)
    payload = read_json(proposal_file)
    require_current_round(manifest, task, payload)
    profile = profile_from_manifest(manifest)
    try:
        candidates = validate_topic_payload(
            payload, utterances, batch_id=batch_id,
            fingerprint=fingerprint,
            profile=profile,
            min_duration_s=task.get("policy", {}).get("duration", {}).get("minSeconds", LEGACY_MIN_DURATION_S),
            editor=(manifest.get("isolatedTopics") or {}).get("editorVersion") == "v3-fast",
            allow_empty=allow_empty,
            whole_source=(whole_source if whole_source is not None else
                          (manifest.get("isolatedTopics") or {}).get("wholeSource") is True))
        if evidence_first_review(manifest.get("isolatedTopics") or {}) and any(c["hook"] for c in candidates):
            raise TopicProposalError("正文选题阶段 hook 必须为 null")
    except TopicProposalError as ex:
        raise SystemExit(f"选题提案校验失败，未写入任何结果：{ex}") from None
    report = {
        "batchId": batch_id,
        "topicRoundKey": current_round(manifest)["key"],
        "sourceFingerprint": fingerprint,
        "candidateCount": len(candidates),
        "candidates": candidates,
    }
    return report, utterances, payload


def _write_candidate_outputs(batch_id: str, report: dict, utterances: list) -> None:
    directory = job_dir(batch_id)
    write_json(directory / CANDIDATES_JSON, {
        "version": 2,
        "batchId": batch_id,
        "sourceFingerprint": report["sourceFingerprint"],
        "topicRoundKey": report["topicRoundKey"],
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "candidates": report["candidates"],
    })
    _write_candidate_review(batch_id, report["candidates"], utterances)


def apply_proposals(batch_id: str, proposals_path: str | None = None,
                    dry_run: bool = False, *, allow_empty: bool = False) -> dict:
    manifest = read_manifest(batch_id)
    if manifest.get("stage") not in ("corrected", "sanitized"):
        raise SystemExit(
            f"选题 apply 要求 stage=corrected/sanitized，当前为 {manifest.get('stage')}")
    report, utterances, _ = _validated_candidate_report(
        batch_id, manifest, proposals_path, allow_empty=allow_empty)
    if dry_run:
        return report
    _write_candidate_outputs(batch_id, report, utterances)
    advance_stage(batch_id, "topic_candidates", artifacts={
        "topicCandidates": CANDIDATES_JSON,
        "topicCandidateReview": REVIEW_MD,
        "topics": report["candidateCount"],
        "topicMethod": "local_semantic_agent",
    })
    return report


def revise_proposals(batch_id: str, proposals_path: str, *, incident_id: str,
                     expected_candidates_sha256: str, reason: str,
                     dry_run: bool = False, whole_source_audit: dict | None = None) -> dict:
    """Codex-only repair of an applied, unpublished candidate incident.

    Uses exactly the normal validator and output writer. Never rolls stage back
    or resolves the incident. Old candidate/title files and manifest are archived;
    any write failure restores that set while retaining the failed revision audit.
    """
    from .workflow import workflow_lock
    from .isolated_topics import AUDIT_JSON
    from .isolated_agent import fingerprint
    from .topic_review import REPORT_JSON

    with workflow_lock(batch_id):
        directory = job_dir(batch_id)
        manifest = read_manifest(batch_id)
        orchestration = manifest.get("orchestration") or {}
        if (manifest.get("stage") != "topic_candidates"
                or orchestration.get("state") != "needs_codex"
                or orchestration.get("incidentId") != incident_id):
            raise SystemExit("候选修订仅接受 topic_candidates 的当前 needs_codex 事故")
        if Path(incident_id).name != incident_id or not incident_id.startswith("inc-"):
            raise SystemExit("候选修订诊断编号无效")
        incident = read_json(directory / "incidents" / incident_id / "incident.json")
        if (incident.get("batchId") != batch_id or incident.get("incidentId") != incident_id
                or incident.get("runId") != orchestration.get("runId")
                or incident.get("failedStep") not in (
                    {"isolated_topics"} if whole_source_audit is not None else {"topics"})):
            raise SystemExit("候选修订需要匹配当前批次、run-id 的选题事故")
        reason = _normalize_text(reason, "revision.reason", 8)
        if Path(proposals_path).resolve() == (directory / PROPOSALS_JSON).resolve():
            raise SystemExit("修订提案须使用独立文件，保留当前已应用提案供审计")
        forbidden = ["semantic-plan.json", "feishu-rows.json", "highlight-selection.json",
                     "highlight-selection-audit.json"]
        if (any((directory / name).exists() for name in forbidden)
                or orchestration.get("selectedIndexes")
                or (manifest.get("artifacts") or {}).get("titles")
                or (manifest.get("artifacts") or {}).get("feishuRows")):
            raise SystemExit("已有标题完成、发布行或下游产物，拒绝候选修订")
        title_proposals = directory / "title-proposals.json"
        if title_proposals.exists() and read_json(title_proposals).get("proposals"):
            raise SystemExit("标题提案已填写，拒绝覆盖；须另行处理已有标题工作")
        current_path = directory / CANDIDATES_JSON
        current_bytes = current_path.read_bytes()
        current_hash = hashlib.sha256(current_bytes).hexdigest()
        if current_hash != expected_candidates_sha256:
            raise SystemExit("候选原版本 SHA256 不匹配，拒绝陈旧修订")
        current = json.loads(current_bytes)
        report, utterances, payload = _validated_candidate_report(batch_id, manifest, proposals_path)
        if (current.get("batchId") != batch_id
                or current.get("sourceFingerprint") != report["sourceFingerprint"]):
            raise SystemExit("已应用候选与当前批次或转录指纹不一致，拒绝修订")
        previous, _, _ = _validated_candidate_report(
            batch_id, manifest, None, whole_source=False if whole_source_audit is not None else None)
        if previous["candidates"] != current.get("candidates"):
            raise SystemExit("原提案与已应用候选不一致，拒绝覆盖审计基线")
        if whole_source_audit is not None and (
                whole_source_audit.get("wholeSource") is not True
                or whole_source_audit.get("batchId") != batch_id
                or whole_source_audit.get("topicRoundKey") != report["topicRoundKey"]
                or whole_source_audit.get("sourceFingerprint") != report["sourceFingerprint"]
                or whole_source_audit.get("candidatesFingerprint") != fingerprint(report["candidates"])
                or not whole_source_audit.get("generationSessionIds")):
            raise SystemExit("整条选题生成审计与修订候选不一致")
        report.update({"mode": "incident_revision", "incidentId": incident_id,
                       "previousCandidatesSha256": current_hash, "reason": reason,
                       "dryRun": dry_run})
        if dry_run:
            return report

        revision_id = f"rev-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        archive = directory / "topic-revisions" / revision_id
        archive.mkdir(parents=True, exist_ok=False)
        names = ["manifest.json", TASK_JSON, TASK_MD, PROPOSALS_JSON,
                 CANDIDATES_JSON, REVIEW_MD, "title-task.json", "title-task.md",
                 "title-proposals.json"]
        if whole_source_audit is not None:
            names.extend([AUDIT_JSON, REPORT_JSON])
        originals = {name: (directory / name).read_bytes()
                     if (directory / name).exists() else None for name in names}
        for name, content in originals.items():
            if content is not None:
                (archive / name).write_bytes(content)
        audit = {**report, "revisionId": revision_id, "applied": False,
                 "archive": str(archive.relative_to(directory)),
                 "originalFiles": {name: hashlib.sha256(content).hexdigest()
                                   for name, content in originals.items() if content is not None},
                 "invalidatedTitleFiles": [name for name in names
                                           if name.startswith("title-") and originals[name] is not None]}
        write_json(archive / "revision-report.json", audit)
        write_json(archive / "revision-proposals.json", payload)
        try:
            write_json(directory / PROPOSALS_JSON, payload)
            _write_candidate_outputs(batch_id, report, utterances)
            if whole_source_audit is not None:
                write_json(directory / AUDIT_JSON, whole_source_audit)
                (directory / REPORT_JSON).unlink(missing_ok=True)
            for name in audit["invalidatedTitleFiles"]:
                (directory / name).unlink()
            update_manifest(batch_id, artifacts={
                "topicCandidates": CANDIDATES_JSON, "topicCandidateReview": REVIEW_MD,
                "topicProposals": PROPOSALS_JSON, "topics": report["candidateCount"],
                "topicRevisionReport": str((archive / "revision-report.json").relative_to(directory)),
                "titleTask": None, "titleTaskReview": None, "titleProposals": None,
                "titleFormulaLibraryFingerprint": None,
                **({"topicReview": None, "topicReviewCounts": None}
                   if whole_source_audit is not None else {}),
            })
            audit["applied"] = True
            audit["candidatesSha256After"] = hashlib.sha256(current_path.read_bytes()).hexdigest()
            write_json(archive / "revision-report.json", audit)
        except BaseException:
            for name, content in originals.items():
                path = directory / name
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(content)
            audit["applied"] = False
            audit["rolledBack"] = True
            write_json(archive / "revision-report.json", audit)
            raise
        return audit


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="本地语义选题 Agent 任务与校验器")
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--job", required=True)
    prepare.add_argument("--target-count", type=int, default=None,
                         help="兼容旧命令；已废弃并忽略，不再限制选题数量")
    prepare.add_argument("--window-size", type=int, default=80)
    apply_cmd = sub.add_parser("apply")
    apply_cmd.add_argument("--job", required=True)
    apply_cmd.add_argument("--proposals", default=None)
    apply_cmd.add_argument("--dry-run", action="store_true")
    revise_cmd = sub.add_parser("revise", help="Codex专用：修订当前选题事故，保留阶段和事故闸门")
    revise_cmd.add_argument("--job", required=True)
    revise_cmd.add_argument("--proposals", required=True)
    revise_cmd.add_argument("--incident-id", required=True)
    revise_cmd.add_argument("--expected-candidates-sha256", required=True)
    revise_cmd.add_argument("--reason", required=True)
    revise_cmd.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.command == "prepare":
        task = prepare_task(
            args.job, target_count=args.target_count, window_size=args.window_size)
        print(f"[选题准备完成] {task['utteranceCount']} 句，按语义完整性产出，不限条数")
        if args.target_count is not None:
            print("[兼容提示] --target-count 已废弃并忽略，不得按旧数量凑选题")
        print(f"                 任务 → {job_dir(args.job) / TASK_MD}")
        print(f"                 提案 → {job_dir(args.job) / PROPOSALS_JSON}")
        return 0
    if args.command == "revise":
        report = revise_proposals(
            args.job, args.proposals, incident_id=args.incident_id,
            expected_candidates_sha256=args.expected_candidates_sha256,
            reason=args.reason, dry_run=args.dry_run)
    else:
        report = apply_proposals(args.job, args.proposals, args.dry_run)
    label = "校验通过" if args.dry_run else "候选完成"
    print(f"[{label}] {report['candidateCount']} 条候选；程序仅校验结构、边界与指纹，语义以审阅为准")
    if args.command == "revise":
        print("           选题事故闸门保持；修订核验后由Codex正式 resolve-incident")
        return 0
    if not args.dry_run:
        print(f"           下一步 → python -m pipeline.title_agent prepare --job {args.job}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
