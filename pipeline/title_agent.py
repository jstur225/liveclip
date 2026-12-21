#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本地标题 Agent：为每条语义候选生成唯一正式标题。

标题 Agent 在选题候选及契约要求的正文审核完成后运行。它读取每条最终片段和完整DBS
标题方法，75公式仅辅助表达；同一次调用比较主标题/短标题组合，只提交一组最终文案。完成后才生成 semantic-plan、
feishu-rows 和完整审阅稿，并把 stage 推进到 planned。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

from .config import ROOT, ensure_utf8_stdout
from .core.chinese import contains_emoji, is_simplified_or_protected
from .core.job import advance_stage, job_dir, read_manifest, update_manifest
from .core.utils import ms_to_clock, read_json, write_json
from .ip_profiles import profile_from_manifest
from .publish_text_policy import (
    active_replacements,
    build_video_description,
    load_publish_lexicon,
    record_job_policy_report,
    rewrite_generated_text,
)
from .topic_agent import (ACCOUNT_FIXED_TAGS, ACCOUNTS, CANDIDATES_JSON,
                          source_fingerprint)
from .topics_local import build_feishu_rows, material_type_from_manifest
from . import title_method


TASK_JSON = "title-task.json"
TASK_MD = "title-task.md"
PROPOSALS_JSON = "title-proposals.json"
PLAN_JSON = "semantic-plan.json"
FEISHU_ROWS_JSON = "feishu-rows.json"
REVIEW_MD = "选题审阅稿.md"
FORMULA_LIBRARY = ROOT / ".claude" / "skills" / "topic" / "dbs-xhs-title.md"

# Shared by body-first review, legacy file tasks and derived-topic generation.
# These are writing instructions within the existing call, not another gate.
TITLE_WRITING_RULES = (
    "任务状态：已拍好的长视频，当前切片正文和边界已锁定，不补拍、不改正文；"
    "本流水线已授权你在同一次生成内代选方向，直接交付一组主标题与视频号短标题。",
    "先通读完整切片，写清整段提供的故事、判断、解释或体验，再找具体受众及其处境。"
    "面向陌生观众，区分为什么停下和为什么继续，不把内容强行改成教程。",
    "记录输入原标题、原文强句，以及不可轻易丢失的数字、事件、经历和反差。"
    "审核takeaway、核心观点与理由只是背景，避免把‘讲者谈/称/认为’等第三人称审核摘要直接当发布文案。",
    "按完整DBS方法比较可兑现方向：原说法先进入比较，再逐个判断能否删去非必要行业限定、"
    "换成观众日常说法或连接正文已出现的更广问题。每个方向写清谁在意、为什么看、正文何处兑现；"
    "保留1～4个真正不同的方向，不把同义改写或只讲某一小段当成完整切片的新方向，不凑数。",
    "同时比较受众关切、原素材辨识度、正文兑现与账号商业目标。原句有吸引力且能兑现时，"
    "新标题须有明确优势才替换；只因更完整、更平稳、更抽象而改写则保留原句。",
    "方向确定后先写自然完整的中文，再压为主标题最多20字、短标题最多8字（标点、数字、字母均计数），"
    "简体中文、不含Emoji和D编号。短标题独立可读，同主题并保留看点，不机械截取主标题前8字。"
    "压字数不静默丢掉选定的核心数字、冲突和主体；必要时换更简单的完整命题。",
    "允许不影响主旨的概括、强调与次要条件省略，不默认加入‘自述/据称/认为’等审稿限定。"
    "只在会误导核心理解、夸大交易承诺、把个案当普遍保证时补最短必要语境，保留个人说法的不确定性；"
    "原文第一人称经历可沿用，不冒用第一人称，不虚构数字、经历、收入、疗效或因果。",
    "写后遮住正文和另一标题，检查各自主题可懂、措辞自然、仍有继续看的理由且完整正文能兑现。"
    "只提交最好的一组最终文案；方向示例仅存入titlePlan过程记录，不作为多条待发布标题。"
    "视频描述由程序使用最终主标题及现有Tag组装，模型不另写描述。",
    "75公式只作角度选定后的表达参考，不替代DBS判断；不为凑张力项数夸大。"
    "reason用大白话说明观众为什么愿意看，不能只写‘准确概括’或‘保留讲者视角’。",
)


def title_writing_instructions() -> str:
    method, _ = title_method.load_method()
    adapter = "\n".join(f"- {rule}" for rule in TITLE_WRITING_RULES)
    return (adapter + "\n\n以下为完整DBS默认方法原文及所需参考文件：\n" + method
        + "\n\n## 本流水线执行约定（资料中的交互和平台默认值按此适配）\n" + adapter
        + "\n本任务只处理同一已锁定切片的主标题、8字短标题；不用发方向菜单或等待人工，"
          "不生成封面、口播、多平台版本，不开子任务或独立传播复审。正文证据须逐字摘录。"
          "不输出备选发布标题；在最终proposal内增加titlePlan，记录本次实际选择依据，结构如下：\n"
        + json.dumps(title_method.PLAN_SCHEMA, ensure_ascii=False))


def title_generation_fingerprint() -> str:
    payload = {"methodSource": title_method.load_method()[1], "rules": TITLE_WRITING_RULES,
               "schema": title_method.PLAN_SCHEMA}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


FORMULA_TYPES = (
    (1, 6, "认知冲突"),
    (7, 12, "好奇缺口"),
    (13, 20, "恐惧/损失"),
    (21, 25, "身份代入"),
    (26, 32, "数字锚定"),
    (33, 40, "结果承诺"),
    (41, 47, "社会证明"),
    (48, 55, "争议/挑衅"),
    (56, 60, "场景/条件"),
    (61, 66, "行动号召"),
    (67, 71, "权威借力"),
    (72, 75, "互动/测试"),
)


class TitleProposalError(ValueError):
    pass


class TitleLengthError(TitleProposalError):
    def __init__(self, message: str, title: str, limit: int, changes: list[dict]):
        super().__init__(message)
        self.published_length = len(title)
        self.published_text = title
        self.limit = limit
        self.changes = changes


class TitleReviewOutputError(TitleProposalError):
    def __init__(self, message: str, session_ids: list[str]):
        super().__init__(message)
        self.session_ids = session_ids


def build_publish_tags(candidate: dict, profile: dict | None = None) -> list[str]:
    """Build ordered hashtags for one single-account topic and IP profile."""
    fixed_tags_by_account = ((profile or {}).get("fixedTagsByAccount")
                             or ACCOUNT_FIXED_TAGS)
    accounts = candidate.get("account") or []
    if len(accounts) != 1 or accounts[0] not in fixed_tags_by_account:
        raise TitleProposalError("每条选题必须且只能有一个有效发布账号")
    ai_tags = candidate.get("aiTags") or []
    if len(ai_tags) != 2:
        raise TitleProposalError("每条选题必须包含两个AI主题Tag")
    bare_tags = [*fixed_tags_by_account[accounts[0]], *ai_tags]
    if len(set(bare_tags)) != len(bare_tags):
        raise TitleProposalError("最终发布Tag必须互不重复")
    return [f"#{tag}" for tag in bare_tags]


def formula_type(formula_id: int) -> str:
    for start, end, name in FORMULA_TYPES:
        if start <= formula_id <= end:
            return name
    raise TitleProposalError(f"公式编号必须为 1~75：{formula_id}")


def formula_library_fingerprint(path: Path = FORMULA_LIBRARY) -> str:
    if not path.exists():
        raise TitleProposalError(f"找不到标题公式库：{path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _clip_text(utterances: list, candidate: dict) -> str:
    start = candidate["startUtteranceIndex"]
    end = candidate["endUtteranceIndex"]
    return "".join(row["text"] for row in utterances[start:end + 1])


def _content_lines(utterances: list, candidate: dict) -> list[str]:
    start = candidate["startUtteranceIndex"]
    end = candidate["endUtteranceIndex"]
    return [
        f"[{ms_to_clock(row['start_time'], with_ms=False)}] {row['text']}"
        for row in utterances[start:end + 1]
    ]


def validate_title_payload(payload: dict, candidates: list, utterances: list, *,
                           batch_id: str, source_fp: str, formula_fp: str,
                           publish_lexicon=None, require_method_plan=False) -> list[dict]:
    if payload.get("batchId") != batch_id:
        raise TitleProposalError("batchId 不匹配")
    if payload.get("sourceFingerprint") != source_fp:
        raise TitleProposalError("转录指纹不匹配")
    if payload.get("formulaLibraryFingerprint") != formula_fp:
        raise TitleProposalError("75公式库在 prepare 后发生变化，请重新 prepare")
    if (publish_lexicon is not None
            and payload.get("publishLexiconFingerprint") != publish_lexicon.fingerprint):
        raise TitleProposalError("纠错词表在标题 prepare 后发生变化，请重新 prepare")
    raw = payload.get("proposals")
    if not isinstance(raw, list):
        raise TitleProposalError("proposals 必须是数组")
    if len(raw) != len(candidates):
        raise TitleProposalError(
            f"每条选题必须且只能有一个标题：候选 {len(candidates)}，标题 {len(raw)}")

    by_index = {item["topicIndex"]: item for item in candidates}
    results = []
    seen_indexes = set()
    seen_titles = set()
    for position, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise TitleProposalError(f"第 {position} 条标题必须是对象")
        if "candidates" in item or "alternativeTitles" in item:
            raise TitleProposalError("标题 Agent 禁止输出多个候选标题")
        try:
            topic_index = int(item["topicIndex"])
            formula_id = int(item["formulaId"])
        except (KeyError, TypeError, ValueError):
            raise TitleProposalError(f"第 {position} 条 topicIndex/formulaId 无效") from None
        if topic_index not in by_index:
            raise TitleProposalError(f"标题引用不存在的选题 D{topic_index}")
        if topic_index in seen_indexes:
            raise TitleProposalError(f"D{topic_index} 出现多个标题")
        seen_indexes.add(topic_index)
        raw_title = str(item.get("title") or "").strip()
        title, title_changes = (
            rewrite_generated_text(raw_title, publish_lexicon, field="标题", context={
                "index": topic_index,
            }) if publish_lexicon is not None else (raw_title, []))
        title = title.strip()
        if not title or "\n" in title or "\r" in title:
            raise TitleProposalError(f"D{topic_index} 标题不能为空或换行")
        if title.startswith(f"D{topic_index}") or "｜" in title:
            raise TitleProposalError(f"D{topic_index} 标题只填正文，不要包含编号前缀")
        if len(title) > 20:
            raise TitleLengthError(f"D{topic_index} 标题超过20字：{title}", title, 20, title_changes)
        if contains_emoji(title):
            raise TitleProposalError(f"D{topic_index} 标题不能包含Emoji：{title}")
        if not is_simplified_or_protected(title):
            raise TitleProposalError(f"D{topic_index} 标题必须为简体中文")
        if title in seen_titles:
            raise TitleProposalError(f"标题重复：{title}")
        seen_titles.add(title)
        kind = formula_type(formula_id)
        evidence = str(item.get("evidence") or "").strip()
        clip_text = _clip_text(utterances, by_index[topic_index])
        if len(evidence) < 2 or evidence not in clip_text:
            raise TitleProposalError(
                f"D{topic_index} evidence 必须是片段原文中的连续摘录")
        reason = str(item.get("reason") or "").strip()
        if len(reason) < 6:
            raise TitleProposalError(f"D{topic_index} reason 不能为空或过短")
        if not is_simplified_or_protected(reason):
            raise TitleProposalError(f"D{topic_index} reason 必须为简体中文")
        raw_short_title = str(item.get("shortTitle") or "").strip()
        short_title, short_title_changes = (
            rewrite_generated_text(
                raw_short_title, publish_lexicon, field="视频号短标题",
                context={"index": topic_index})
            if publish_lexicon is not None else (raw_short_title, []))
        short_title = short_title.strip()
        if not short_title or "\n" in short_title or "\r" in short_title:
            raise TitleProposalError(f"D{topic_index} 短标题不能为空或换行")
        if short_title.startswith(f"D{topic_index}") or "｜" in short_title:
            raise TitleProposalError(
                f"D{topic_index} 短标题必须去掉编号且不超过8字：{short_title}")
        if len(short_title) > 8:
            raise TitleLengthError(f"D{topic_index} 短标题必须去掉编号且不超过8字：{short_title}",
                                   short_title, 8, short_title_changes)
        if contains_emoji(short_title):
            raise TitleProposalError(
                f"D{topic_index} 短标题不能包含Emoji：{short_title}")
        if not is_simplified_or_protected(short_title):
            raise TitleProposalError(f"D{topic_index} 短标题必须为简体中文")
        result = {
            "topicIndex": topic_index,
            "title": title,
            "shortTitle": short_title,
            "formulaId": formula_id,
            "formulaType": kind,
            "evidence": evidence,
            "reason": reason,
        }
        if require_method_plan or "titlePlan" in item:
            try:
                result["titlePlan"] = title_method.validate_plan(item.get("titlePlan"), clip_text)
            except ValueError as error:
                raise TitleProposalError(f"D{topic_index} {error}") from None
        if title_changes or short_title_changes:
            result["publishTextChanges"] = [*title_changes, *short_title_changes]
        results.append(result)
    if seen_indexes != set(by_index):
        missing = sorted(set(by_index) - seen_indexes)
        raise TitleProposalError(f"以下选题缺少标题：{missing}")
    return sorted(results, key=lambda item: item["topicIndex"])


def prepare_review_title(batch_id, candidate, utterances, takeaway, call, *,
                         reserved_titles=(), publish_lexicon=None):
    """Prepare one grounded title without reopening a body decision."""
    from .isolated_topics import source_rows
    index = candidate["topicIndex"]
    task = f"{'unique-' if reserved_titles else ''}title-{index:04d}"
    formula_fp = formula_library_fingerprint()
    source_fp = source_fingerprint(utterances)
    prompt = (
        "根据锁定的直播切片正文，在本次生成内一起优化正式主标题和视频号短标题。\n"
        + title_writing_instructions()
        + "\n不得使用已占用标题。"
        '返回JSON {"proposals":[{"topicIndex":编号,"title":"标题","shortTitle":"短标题",'
        '"formulaId":1到75,"evidence":"支持标题的连续正文原话","reason":"至少6字的具体理由"}]}。\n'
        + FORMULA_LIBRARY.read_text(encoding="utf-8"))
    material = {"topicIndex": index, "takeaway": takeaway,
                "body": source_rows(utterances, candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]),
                "title": candidate.get("publishTitle"), "shortTitle": candidate.get("shortTitle"),
                "reservedTitles": list(reserved_titles)}
    method_fp = title_generation_fingerprint()
    material["titleMethod"] = {"version": title_method.VERSION, "fingerprint": method_fp}
    manifest = read_manifest(batch_id) if (job_dir(batch_id) / "manifest.json").is_file() else {}
    material["account"] = candidate.get("account", [])
    if (manifest.get("orchestration") or {}).get("workflowVersion") == "v3-fast":
        from . import v3_title
        base = dict(batchId=batch_id, sourceFingerprint=source_fp, formulaLibraryFingerprint=formula_fp)
        if publish_lexicon is not None:
            base["publishLexiconFingerprint"] = publish_lexicon.fingerprint
        return v3_title.prepare(manifest, candidate, utterances, call, task, prompt, material, base, publish_lexicon)
    if publish_lexicon is not None:
        context = "\n".join([takeaway, material["title"] or "", material["shortTitle"] or "",
                             *(row["text"] for row in material["body"])])
        replacements = [{"from": source, "to": target}
                        for source, target in sorted(active_replacements(publish_lexicon).items())
                        if len(target) > len(source) and (source in context or target in context)]
        if replacements:
            material["publicationReplacements"] = replacements
            prompt += "\n对照 publicationReplacements 先计算发布后字数，主标题最多20字，短标题最多8字。"
    sessions = []
    suffix = ""
    for attempt in range(2):
        receipt = call(task + suffix, prompt, material)
        sessions.append(receipt["sessionId"])
        payload = {**receipt["result"], "batchId": batch_id, "sourceFingerprint": source_fp,
                   "formulaLibraryFingerprint": formula_fp}
        if publish_lexicon is not None:
            payload["publishLexiconFingerprint"] = publish_lexicon.fingerprint
        try:
            title, = validate_title_payload(payload, [candidate], utterances, batch_id=batch_id,
                                            source_fp=source_fp, formula_fp=formula_fp,
                                            publish_lexicon=publish_lexicon, require_method_plan=True)
            if title["title"] in reserved_titles:
                raise TitleProposalError("主标题与本批已保留标题重复")
        except TitleProposalError as error:
            if attempt:
                raise TitleReviewOutputError(str(error), sessions) from None
            suffix = "-schema2"
            material = {**material, "validationError": str(error), "previousResult": receipt["result"]}
            prompt += "\n按校验反馈调整标题；发布词表可能使词变长，请缩短对应标题并保留原意。"
            prompt += "上一轮结果见previousResult，只修具体不合格项，保留已经选定的方向、原文数字和其他合格字段。"
            if isinstance(error, TitleLengthError) and error.limit == 8:
                prompt += "本次仅短标题超长，保持上一轮主标题逐字不变，只缩短shortTitle。"
            if isinstance(error, TitleLengthError):
                if error.changes:
                    suffix = "-schema2-lexicon"
                replacements = dict.fromkeys((change["recognizedTerm"], change["correctedTerm"])
                                             for change in error.changes)
                material["publicationLength"] = {
                    "field": "视频号短标题" if error.limit == 8 else "标题",
                    "actual": error.published_length, "limit": error.limit,
                    "replacements": [{"from": source, "to": target} for source, target in replacements],
                }
                material["publicationCharacters"] = list(error.published_text)
                prompt += ("\n逐处应用 publicationLength 的实际替换后再数长度，中文、英文字母和标点各占1个字符。"
                           "阿拉伯数字每一位也各占1字符，例如200占3字，不是1字；publicationCharacters已逐字拆开。"
                           f"当前实际{error.published_length}字，上限{error.limit}字，至少删{error.published_length-error.limit}字，不能返回原超长文本。"
                           "可以概括原文重点，删掉重复词和列举，为字数留余量。evidence 从正文逐字摘录。")
            continue
        raw = payload["proposals"][0]
        return ({**candidate, "publishTitle": title["title"], "shortTitle": title["shortTitle"],
                 "titleAudit": title, "titleSessionId": receipt["sessionId"],
                 "titleDraft": {key: raw[key] for key in ("title", "shortTitle")}}, sessions)


def prepare_task(batch_id: str) -> dict:
    from .topic_rounds import current_round, require_current_round
    manifest = read_manifest(batch_id)
    profile = profile_from_manifest(manifest)
    if manifest.get("stage") != "topic_candidates":
        raise SystemExit(
            f"标题 prepare 要求 stage=topic_candidates，当前为 {manifest.get('stage')}")
    directory = job_dir(batch_id)
    source = read_json(directory / "semantic-source.json")
    utterances = source["result"]["utterances"]
    source_fp = source_fingerprint(utterances)
    candidate_payload = read_json(directory / CANDIDATES_JSON)
    require_current_round(manifest, candidate_payload)
    if candidate_payload.get("sourceFingerprint") != source_fp:
        raise SystemExit("选题候选与当前纠错字幕指纹不一致")
    candidates = candidate_payload.get("candidates") or []
    from .isolated_topics import enabled as isolated_enabled
    if isolated_enabled(manifest):
        from .topic_review import load_report, production_candidates
        candidates = production_candidates(batch_id, load_report(batch_id))
        if not candidates:
            raise SystemExit("没有独立审核通过的选题，不能生成标题")
    if not candidates:
        raise SystemExit("topic-candidates.json 没有候选")
    formula_fp = formula_library_fingerprint()
    publish_lexicon = load_publish_lexicon()
    publish_mappings = [
        {"recognizedTerm": source, "correctedTerm": target}
        for source, target in sorted(publish_lexicon.known.items())
        if source and target and source != target
    ]
    items = []
    for candidate in candidates:
        items.append({
            **candidate,
            "content": _content_lines(utterances, candidate),
        })
    task = {
        "version": 1,
        "batchId": batch_id,
        "topicRoundKey": current_round(manifest)["key"],
        "sourceFingerprint": source_fp,
        "formulaLibraryPath": str(FORMULA_LIBRARY.relative_to(ROOT)).replace("\\", "/"),
        "formulaLibraryFingerprint": formula_fp,
        "titleMethodFingerprint": title_generation_fingerprint(),
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "topicCount": len(candidates),
        "policy": {
            "ip": {"id": profile["id"], "name": profile["name"]},
            "output": "每条选题只输出一个最终标题和一个8字内短标题",
            "formula": "先完成DBS受众/角度/原句比较，再用75公式辅助表达，标注1~75公式编号",
            "writing": list(TITLE_WRITING_RULES),
            "quality": [
                "标题不超过20字（含标点）",
                "标题必须能由片段原文支持，不虚构数字、结果或身份",
                "针对相关观众突出一个正文已兑现的具体看点，传播表达以writing要求为准",
                "标题正文不带 D 编号，编号由程序统一添加",
                "标题和短标题均不得包含Emoji",
                "短标题与最终主标题同主题，独立可读且保留看点，不机械截短；不超过8字且不带D编号",
                "标题、短标题和主题Tag禁止输出纠错词表识别词，必须使用批准纠正词",
            ],
            "publishLexiconMappings": publish_mappings,
        },
        "items": items,
    }
    write_json(directory / TASK_JSON, task)
    write_json(directory / PROPOSALS_JSON, {
        "version": 1,
        "batchId": batch_id,
        "topicRoundKey": current_round(manifest)["key"],
        "sourceFingerprint": source_fp,
        "formulaLibraryFingerprint": formula_fp,
        "titleMethodFingerprint": task["titleMethodFingerprint"],
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "proposals": [],
    })
    lines = [
        f"# 本地标题任务：{batch_id}", "",
        f"- 选题：{len(candidates)} 条", "- 每条只提交一个最终标题，不输出备选。",
        "- 同时提交一个根据标题提炼的短标题，短标题≤8字。",
        "- 标题与短标题均禁止Emoji；先完成DBS受众/方向/原句比较，再标注75公式编号并提供原文证据，不为套公式凑张力。", "",
        "## 主标题与视频号短标题联合写作要求", "", title_writing_instructions(), "",
        "- 禁止重新生成以下识别词；必须使用箭头右侧批准写法：",
        *(f"  - `{item['recognizedTerm']}` → `{item['correctedTerm']}`"
          for item in publish_mappings), "",
    ]
    for item in items:
        lines += [
            f"## D{item['topicIndex']}｜{item['coreViewpoint']}",
            f"- 账号：{'、'.join(item['account'])}",
            f"- AI主题Tag：{' '.join('#' + tag for tag in item['aiTags'])}",
            f"- 时长：{item['durationMs'] / 1000:.1f} 秒",
            f"- 入选理由：{item['selectionReason']}", "",
            *item["content"], "",
        ]
    lines += ["# 75公式库", "", FORMULA_LIBRARY.read_text(encoding="utf-8")]
    (directory / TASK_MD).write_text("\n".join(lines) + "\n", encoding="utf-8")
    update_manifest(batch_id, artifacts={
        "titleTask": TASK_JSON,
        "titleTaskReview": TASK_MD,
        "titleProposals": PROPOSALS_JSON,
        "titleFormulaLibraryFingerprint": formula_fp,
    })
    return task


def _final_plan(candidates: list, titles: list,
                 profile: dict | None = None, *, publish_lexicon=None,
                 publish_changes: list[dict] | None = None) -> list[dict]:
    title_by_index = {item["topicIndex"]: item for item in titles}
    plan = []
    for candidate in candidates:
        index = candidate["topicIndex"]
        title = title_by_index[index]
        raw_publish_tags = build_publish_tags(candidate, profile)
        publish_tags = []
        for raw_tag in raw_publish_tags:
            tag, changes = (
                rewrite_generated_text(
                    raw_tag, publish_lexicon, field="发布Tag", context={"index": index})
                if publish_lexicon is not None else (raw_tag, []))
            publish_tags.append(tag)
            if publish_changes is not None:
                publish_changes.extend(changes)
        if len(set(publish_tags)) != len(publish_tags):
            raise TitleProposalError(f"D{index} 词表替换后发布Tag重复")
        # Both components already use their final publication spelling. A
        # second rewrite of the assembled description can diverge from title.
        video_description = build_video_description(title["title"], publish_tags)
        plan.append({
            "index": index,
            "title": f"D{index}｜{title['title']}",
            "titleLines": [title["title"]],
            "shortTitle": title["shortTitle"],
            "videoDescription": video_description,
            "publishTags": publish_tags,
            "coreViewpoint": candidate["coreViewpoint"],
            "account": candidate["account"],
            "keywords": candidate["keywords"],
            "startUtteranceIndex": candidate["startUtteranceIndex"],
            "endUtteranceIndex": candidate["endUtteranceIndex"],
            "hook": candidate.get("hook"),
            "selectionAudit": {
                "openingReason": candidate["openingReason"],
                "closingReason": candidate["closingReason"],
                "completenessReason": candidate["completenessReason"],
                "selectionReason": candidate["selectionReason"],
                "overlapReason": candidate.get("overlapReason", ""),
            },
            "titleAudit": {
                "formulaId": title["formulaId"],
                "formulaType": title["formulaType"],
                "evidence": title["evidence"],
                "reason": title["reason"],
                **({"titlePlan": title["titlePlan"]} if "titlePlan" in title else {}),
            },
        })
    return plan


def _write_final_review(batch_id: str, plan: list, utterances: list) -> None:
    lines = [f"# 完整选题审阅稿：{batch_id}", "", f"完整选题：{len(plan)} 条"]
    for item in plan:
        start, end = item["startUtteranceIndex"], item["endUtteranceIndex"]
        title_audit = item["titleAudit"]
        lines += [
            "", f"## {item['title']}",
            f"- 核心观点：{item['coreViewpoint']}",
            f"- 账号：{'、'.join(item['account'])}",
            f"- 短标题：{item['shortTitle']}",
            f"- 视频描述：{item['videoDescription'].replace(chr(10), ' / ')}",
            f"- 范围：U{start:04d}-U{end:04d}",
            f"- 时间：{ms_to_clock(utterances[start]['start_time'], with_ms=False)} - "
            f"{ms_to_clock(utterances[end]['end_time'], with_ms=False)}",
            f"- 标题公式：#{title_audit['formulaId']} {title_audit['formulaType']}",
            f"- 标题依据：{title_audit['reason']}", "",
            *_content_lines(utterances, {
                "startUtteranceIndex": start,
                "endUtteranceIndex": end,
            }),
        ]
    (job_dir(batch_id) / REVIEW_MD).write_text("\n".join(lines) + "\n", encoding="utf-8")


def apply_proposals(batch_id: str, proposals_path: str | None = None,
                    dry_run: bool = False) -> dict:
    from .topic_rounds import current_round, require_current_round
    manifest = read_manifest(batch_id)
    if manifest.get("stage") != "topic_candidates":
        raise SystemExit(
            f"标题 apply 要求 stage=topic_candidates，当前为 {manifest.get('stage')}")
    directory = job_dir(batch_id)
    source = read_json(directory / "semantic-source.json")
    utterances = source["result"]["utterances"]
    source_fp = source_fingerprint(utterances)
    candidate_payload = read_json(directory / CANDIDATES_JSON)
    if candidate_payload.get("sourceFingerprint") != source_fp:
        raise SystemExit("选题候选对应的字幕版本已变化，请重新执行 topic_agent prepare/apply")
    candidates = candidate_payload.get("candidates") or []
    from .isolated_topics import enabled as isolated_enabled
    controller_admitted = None
    if isolated_enabled(manifest):
        from .topic_review import load_report, production_candidates, controller_selection
        review_report = load_report(batch_id)
        controller_admitted = controller_selection(batch_id, review_report)
        candidates = production_candidates(batch_id, review_report)
        if not candidates:
            raise SystemExit("没有独立审核通过的选题，不能应用标题")
    formula_fp = formula_library_fingerprint()
    publish_lexicon = load_publish_lexicon()
    if (isolated_enabled(manifest) and manifest["isolatedTopics"].get("bodyFirstReview") is True
            and not controller_admitted):
        if proposals_path:
            raise SystemExit("正文优先审核批次必须使用审核报告中的标题")
        payload = {"batchId": batch_id, "sourceFingerprint": source_fp, "formulaLibraryFingerprint": formula_fp,
                   "publishLexiconFingerprint": publish_lexicon.fingerprint,
                   "topicRoundKey": current_round(manifest)["key"],
                   "proposals": [{**item["titleAudit"], **item.get("titleDraft", {})} for item in candidates]}
    else:
        payload = read_json(proposals_path or str(directory / PROPOSALS_JSON))
    require_current_round(manifest, candidate_payload, payload)
    method_fp = payload.get("titleMethodFingerprint")
    if method_fp is not None and method_fp != title_generation_fingerprint():
        raise SystemExit("DBS标题方法在prepare后已变化，请重新prepare")
    try:
        titles = validate_title_payload(
            payload, candidates, utterances, batch_id=batch_id,
            source_fp=source_fp, formula_fp=formula_fp,
            publish_lexicon=publish_lexicon, require_method_plan=method_fp is not None)
    except TitleProposalError as ex:
        raise SystemExit(f"标题提案校验失败，未写入任何结果：{ex}") from None
    profile = profile_from_manifest(manifest)
    publish_changes = [
        change for title in titles
        for change in title.get("publishTextChanges", [])
    ]
    try:
        plan = _final_plan(
            candidates, titles, profile, publish_lexicon=publish_lexicon,
            publish_changes=publish_changes)
    except TitleProposalError as ex:
        raise SystemExit(f"标题发布文案校验失败，未写入任何结果：{ex}") from None
    report = {
        "batchId": batch_id,
        "topicRoundKey": current_round(manifest)["key"],
        "sourceFingerprint": source_fp,
        "formulaLibraryFingerprint": formula_fp,
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "publishTextChanges": publish_changes,
        "topicCount": len(candidates),
        "titleCount": len(titles),
        "titles": titles,
    }
    if dry_run:
        return report
    manifest = read_manifest(batch_id)
    material_type = material_type_from_manifest(manifest)
    rows = build_feishu_rows(
        plan, utterances, manifest.get("sourcePath", ""),
        material_type, default_accounts=profile["accounts"], source_manifest=manifest)
    for item in plan:
        item["topicRoundKey"] = current_round(manifest)["key"]
    if isolated_enabled(manifest):
        from .isolated_topics import human_review_required
        from .topic_review import locked_highlight
        from .review_presentation import presentation, brief_acceptance_reason
        decisions = {item["topicIndex"]: item for item in review_report["items"]}
        plan_by_index = {item["index"]: item for item in plan}
        for row in rows:
            row.update(presentation(decisions[row["index"]], review_report, utterances))
            row["status"] = "待选" if human_review_required(manifest) else "选中"
            row["productionProgress"] = "待老师选题" if human_review_required(manifest) else "待真人剪辑审字幕"
            row["progressNote"] = (
                f"AI结论：要；原因：{brief_acceptance_reason(decisions[row['index']])}；"
                + ("等待人工二审选题" if human_review_required(manifest) else "等待真人精修字幕"))
            row["highlightContent"] = locked_highlight(plan_by_index[row["index"]], utterances)
            if controller_admitted:
                row["status"] = "待选"
                row["productionProgress"] = "待老师选题"
                row["progressNote"] = "总控决定进入待选。独立审核结论和疑点保留。"
        from .subtitle_recheck import enabled as recheck_enabled, ROW_KEY, PENDING_TEXT
        if recheck_enabled(manifest):
            for row in rows:
                row[ROW_KEY] = PENDING_TEXT
    write_json(directory / PLAN_JSON, plan)
    write_json(directory / FEISHU_ROWS_JSON, {"batchId": batch_id, "topicRoundKey": current_round(manifest)["key"], "rows": rows})
    _write_final_review(batch_id, plan, utterances)
    record_job_policy_report(
        batch_id, publish_lexicon, stage="title_apply", changes=publish_changes)
    advance_stage(batch_id, "planned", artifacts={
        "plan": PLAN_JSON,
        "feishuRows": FEISHU_ROWS_JSON,
        "reviewDoc": REVIEW_MD,
        "topics": len(plan),
        "titles": len(titles),
        "topicMethod": "local_semantic_agent",
        "titleMethod": ("dbs_full_method_single_call" if all("titlePlan" in title for title in titles)
                        else "local_formula_agent_single_best"),
    })
    return report


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="本地标题 Agent 任务与校验器")
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--job", required=True)
    apply_cmd = sub.add_parser("apply")
    apply_cmd.add_argument("--job", required=True)
    apply_cmd.add_argument("--proposals", default=None)
    apply_cmd.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.command == "prepare":
        task = prepare_task(args.job)
        print(f"[标题准备完成] {task['topicCount']} 条，每条只输出一个标题")
        print(f"                 任务 → {job_dir(args.job) / TASK_MD}")
        print(f"                 提案 → {job_dir(args.job) / PROPOSALS_JSON}")
        return 0
    report = apply_proposals(args.job, args.proposals, args.dry_run)
    label = "校验通过" if args.dry_run else "标题完成"
    print(f"[{label}] {report['titleCount']}/{report['topicCount']} 条唯一标题")
    if not args.dry_run:
        print(f"           完整飞书行 → {job_dir(args.job) / FEISHU_ROWS_JSON}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
