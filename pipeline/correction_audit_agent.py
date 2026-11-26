#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Independent lexical-semantic audit between correction and topic selection.

The first correction pass must also clear structural punctuation defects.  A
model can optimize for that machine gate and overlook obvious homophones or
domain terms.  This second task has one job: review every window again for
missed word-level ASR errors.  Topic selection cannot start until its report
exists.
"""
from __future__ import annotations

import argparse
import copy
import sys
import time
from contextlib import nullcontext
from pathlib import Path

from .config import ensure_utf8_stdout
from .correction_lexicon import (
    CorrectionLexiconClient, LexiconError, PendingTermWrite, lexicon_apply_lock,
)
from .correct_agent import (
    LEXICON_APPLY_REPORT_JSON,
    ProposalError,
    _lexicon_hint,
    _task_items,
    _transcript_rows,
    apply_text,
    backup_correction_file,
    candidate_plan,
    check_rules_binding,
    correction_apply_source,
    ensure_terms_preserved,
    lexicon_round_violations,
    protected_lexicon_terms,
    source_fingerprint,
    validate_proposal,
)
from .core.asr_surface import analyze_asr_surface
from .core.job import job_dir, read_manifest, update_manifest
from .core.utils import ms_to_clock, read_json, write_json
from .lexicon_candidates import CANDIDATE_INSTRUCTIONS
from .transcribe import write_review_md


TASK_JSON = "correction-audit-task.json"
TASK_MD = "correction-audit-task.md"
PROPOSALS_JSON = "correction-audit-proposals.json"
REPORT_JSON = "correction-audit-report.json"
LEXICON_SNAPSHOT = "correction-audit-lexicon.json"
APPLY_CHECKPOINT = "correction-audit-apply-checkpoint.json"
SOURCE_BACKUP = "semantic-source.corrected-before-lexical-audit.json"
TRANSCRIPT_BACKUP = "transcript.corrected-before-lexical-audit.json"

LEXICAL_CHECKLIST = [
    "逐句检查同音字、近音字、形近字和不可能搭配",
    "核对星座、行星、宫位、月相等领域词，但不得修改词表保护词",
    "核对成语、固定搭配、人物称谓、数字夹杂和中英文噪声",
    "结合前后句复核单身/有伴、时间方位、因果关系等语义角色",
    "现场指令、口吃和重复只记录在 notes；本轮不得用整句润色冒充字词纠错",
]


def _window_payload(items: list, window_size: int) -> list[dict]:
    return [{
        "windowId": f"W{start // window_size + 1:04d}",
        "startIndex": start,
        "endIndex": min(start + window_size, len(items)) - 1,
        "items": items[start:start + window_size],
    } for start in range(0, len(items), window_size)]


def validate_reviewed_windows(raw, expected_windows: list[dict]) -> list[dict]:
    """Require an explicit completed lexical review for every task window."""
    if not isinstance(raw, list):
        raise ProposalError("reviewedWindows 必须是数组")
    expected = [item["windowId"] for item in expected_windows]
    seen = []
    normalized = []
    for item in raw:
        if not isinstance(item, dict):
            raise ProposalError("reviewedWindows 每项必须是对象")
        window_id = str(item.get("windowId") or "").strip()
        if not window_id or window_id in seen:
            raise ProposalError(f"reviewedWindows 存在空值或重复窗口：{window_id}")
        if item.get("lexicalReviewComplete") is not True:
            raise ProposalError(f"{window_id} 尚未完成字词语义复核")
        notes = item.get("notes", "")
        if not isinstance(notes, str):
            raise ProposalError(f"{window_id} notes 必须是字符串")
        seen.append(window_id)
        normalized.append({
            "windowId": window_id,
            "lexicalReviewComplete": True,
            "notes": notes.strip(),
        })
    if seen != expected:
        raise ProposalError(
            "reviewedWindows 必须按任务顺序完整覆盖所有窗口："
            + ", ".join(expected))
    return normalized


def prepare_task(batch_id: str, window_size: int = 60, context: int = 2,
                 lexicon_client: CorrectionLexiconClient | None = None) -> dict:
    manifest = read_manifest(batch_id)
    if manifest.get("stage") not in {"corrected", "sanitized"}:
        raise SystemExit(
            f"字词漏错复核要求 stage=corrected，当前为 {manifest.get('stage')}")
    directory = job_dir(batch_id)
    if (directory / APPLY_CHECKPOINT).exists() and not (directory / REPORT_JSON).exists():
        raise SystemExit("已有正式字词复核断点，请先接续原提案")
    source = read_json(directory / "semantic-source.json")
    utterances = source["result"]["utterances"]
    fingerprint = source_fingerprint(utterances)
    client = lexicon_client or CorrectionLexiconClient.from_config()
    try:
        lexicon = client.fetch()
    except LexiconError as ex:
        raise SystemExit(f"字词复核前读取飞书唯一词表失败：{ex}") from None

    semantic_source_path = directory / "semantic-source.semantic-corrected.json"
    if not semantic_source_path.exists():
        raise SystemExit(
            "字词复核已停止：缺少第一轮语义中间稿，"
            "请按两轮契约重新执行 correct_agent")
    semantic_utterances = read_json(
        semantic_source_path)["result"]["utterances"]
    lexicon_report = directory / LEXICON_APPLY_REPORT_JSON
    use_scoped = lexicon_report.exists() and read_json(lexicon_report).get("useScopedRules", False)
    lexicon_violations = lexicon_round_violations(
        semantic_utterances, utterances, lexicon, use_scoped=use_scoped)
    if lexicon_violations:
        raise SystemExit(
            "字词复核已停止：当前字幕不等于第一轮中间稿经过词表精确替换的结果，"
            "请先回到 correct_agent 的第二轮处理")

    protected_terms = sorted(
        protected_lexicon_terms(lexicon, include_targets=True, include_pending=False))
    items = _task_items(utterances, context, lexicon, include_pending=False)
    windows = _window_payload(items, window_size)
    task = {
        "version": 1,
        "pass": "lexical_semantic_audit",
        "batchId": batch_id,
        "sourceFingerprint": fingerprint,
        "lexiconFingerprint": lexicon.fingerprint,
        "lexiconRulesFingerprint": lexicon.rules_fingerprint,
        "utteranceCount": len(utterances),
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "instructions": {
            "goal": (
                "独立复核第一遍纠错漏掉的明确字词错误，不处理纯标点、不润色，"
                "不得删除任何已识别的有声文字，口误和复述交给人工终稿"),
            "mandatoryChecklist": LEXICAL_CHECKLIST,
            "coverageGate": (
                "必须逐窗逐句复核，并把 reviewedWindows 中每个窗口的 "
                "lexicalReviewComplete 改为 true；缺一窗口 dry-run 必定失败"),
            "lexiconGate": (
                "飞书词表已经由上一阶段程序精确应用；本轮不得解释、重做或改写"
                "任何生效规则命中或目标词"),
            "unknownPolicy": CANDIDATE_INSTRUCTIONS,
        },
        "protectedLexicon": {
            "fingerprint": lexicon.rules_fingerprint,
            "terms": protected_terms,
            "replacementTargetsExposedAsMappings": False,
        },
        "windows": windows,
    }
    write_json(directory / LEXICON_SNAPSHOT, lexicon.public_dict())
    write_json(directory / TASK_JSON, task)
    write_json(directory / PROPOSALS_JSON, {
        "version": 1,
        "pass": "lexical_semantic_audit",
        "batchId": batch_id,
        "sourceFingerprint": fingerprint,
        "lexiconFingerprint": lexicon.fingerprint,
        "lexiconRulesFingerprint": lexicon.rules_fingerprint,
        "reviewedWindows": [{
            "windowId": window["windowId"],
            "lexicalReviewComplete": False,
            "notes": "",
        } for window in windows],
        "proposals": [],
        "unknownTerms": [],
    })

    lines = [
        f"# 字词语义漏错复核：{batch_id}",
        "",
        f"- 句数：{len(utterances)}",
        f"- 窗口数：{len(windows)}",
        f"- 指纹：`{fingerprint}`",
        "- 这是纠错后的独立第二遍，只找字词语义漏错；不要重复做纯标点清理。",
        "- 词表精确替换已经独立完成；本轮禁止解释或再次应用词表。",
        "- 生效规则中的识别词和纠正词是保护词，提案不得修改其出现次数。",
        "- 必须完整复核所有窗口，并在 proposalFile 中逐项把 lexicalReviewComplete 改为 true。",
        f"- 只提交 high 置信度修改。{CANDIDATE_INSTRUCTIONS}",
        "",
        "## 强制检查清单",
        "",
        *[f"- {item}" for item in LEXICAL_CHECKLIST],
        "",
        "## 词表保护边界",
        "",
        f"- 已由程序精确应用的词对：{len(lexicon.known)}",
        f"- 待人工确认：{len(lexicon.pending)}",
        f"- 受保护的源词与目标词：{len(protected_terms)}",
    ]
    if protected_terms:
        lines += ["", "### 本轮禁止修改"]
        lines += [f"- `{term}`" for term in protected_terms]
    for window in windows:
        lines += [
            "",
            f"## {window['windowId']} · U{window['startIndex']:04d}-U{window['endIndex']:04d}",
            "",
            "完成本窗口后，必须在提案文件中标记 `lexicalReviewComplete: true`。",
        ]
        for item in window["items"]:
            lines.append(
                f"- [U{item['index']:04d}] "
                f"[{ms_to_clock(item['startTime'], with_ms=False)} - "
                f"{ms_to_clock(item['endTime'], with_ms=False)}] {item['text']}"
                f"{_lexicon_hint(item)}")
    (directory / TASK_MD).write_text("\n".join(lines) + "\n", encoding="utf-8")
    update_manifest(batch_id, artifacts={
        "correctionAuditTask": TASK_JSON,
        "correctionAuditTaskReview": TASK_MD,
        "correctionAuditProposals": PROPOSALS_JSON,
        "correctionAuditLexiconSnapshot": LEXICON_SNAPSHOT,
    })
    return task


def apply_proposals(batch_id: str, proposals_path: str | None = None,
                    dry_run: bool = False,
                    lexicon_client: CorrectionLexiconClient | None = None) -> dict:
    try:
        with nullcontext() if dry_run else lexicon_apply_lock(job_dir(batch_id).parent):
            return _apply_proposals(batch_id, proposals_path, dry_run, lexicon_client)
    except LexiconError as ex:
        raise SystemExit(f"应用字词复核失败：{ex}") from None


def _apply_proposals(batch_id, proposals_path, dry_run, lexicon_client):
    manifest = read_manifest(batch_id)
    if manifest.get("stage") not in {"corrected", "sanitized"}:
        raise SystemExit(
            f"应用字词复核要求 stage=corrected，当前为 {manifest.get('stage')}")
    directory = job_dir(batch_id)
    source_path = directory / "semantic-source.json"
    transcript_path = directory / "transcript.json"
    proposal_file = Path(proposals_path) if proposals_path else directory / PROPOSALS_JSON
    payload = read_json(proposal_file)
    task = read_json(directory / TASK_JSON)
    if payload.get("batchId") != batch_id:
        raise SystemExit("字词复核提案 batchId 不匹配")
    client = lexicon_client or CorrectionLexiconClient.from_config()
    checkpoint = PendingTermWrite(directory / APPLY_CHECKPOINT, payload)
    fingerprint = payload.get("sourceFingerprint")
    source = correction_apply_source(source_path, directory / SOURCE_BACKUP,
                                     fingerprint, checkpoint)
    utterances = source["result"]["utterances"]
    live_lexicon = client.fetch()
    lexicon = checkpoint.baseline(live_lexicon)
    if not checkpoint.matches(lexicon):
        raise SystemExit("飞书生效纠错规则在字词复核 prepare 后发生变化，请重新 prepare")

    try:
        check_rules_binding(payload, task)
        reviewed_windows = validate_reviewed_windows(
            payload.get("reviewedWindows"), task.get("windows") or [])
        candidates, unknown_terms, unknown_contexts = candidate_plan(
            payload.get("unknownTerms", []), utterances, lexicon, manifest, directory,
            checkpoint)
    except ValueError as ex:
        raise SystemExit(f"字词复核覆盖校验失败，未写入任何修改：{ex}") from None
    audit_protected_terms = protected_lexicon_terms(
        lexicon, include_targets=True, include_pending=not checkpoint.rules_only)

    raw_proposals = payload.get("proposals")
    if not isinstance(raw_proposals, list):
        raise SystemExit("字词复核 proposals 必须是数组")
    validated = []
    errors = []
    seen = set()
    for position, proposal in enumerate(raw_proposals, 1):
        try:
            item = validate_proposal(
                proposal, utterances, batch_id=batch_id, fingerprint=fingerprint,
                min_confidence="high")
            if item["utteranceIndex"] in seen:
                raise ProposalError(f"U{item['utteranceIndex']:04d} 重复提案")
            if item["category"] in {"句中错断", "标点", "标点错误"}:
                raise ProposalError("第二遍只允许字词语义纠错，不接受纯标点提案")
            ensure_terms_preserved(
                item, audit_protected_terms, label="词表源词或目标词")
            if not checkpoint.rules_only and checkpoint.plan is not None:
                ensure_terms_preserved(item, unknown_terms["new"], label="本轮未知词")
            seen.add(item["utteranceIndex"])
            validated.append(item)
        except ProposalError as ex:
            errors.append({"proposal": position, "error": str(ex)})
    if errors:
        raise SystemExit("字词复核提案校验失败，未写入任何修改：\n" + "\n".join(
            f"- #{item['proposal']}: {item['error']}" for item in errors))

    preview_utterances = copy.deepcopy(utterances)
    for item in validated:
        apply_text(preview_utterances[item["utteranceIndex"]], item["correctedText"])
    surface_quality = analyze_asr_surface(preview_utterances)
    if not surface_quality["readyForTopicSelection"]:
        raise SystemExit("字词复核意外破坏了字幕结构，未写入任何修改")

    preview = {
        "version": 1,
        "batchId": batch_id,
        "dryRun": dry_run,
        "sourceFingerprintBefore": fingerprint,
        "lexiconFingerprint": lexicon.fingerprint,
        "lexiconRulesFingerprint": lexicon.rules_fingerprint,
        "reviewedWindows": reviewed_windows,
        "proposalCount": len(raw_proposals),
        "appliedCount": len(validated),
        "unknownTerms": unknown_terms,
        "lexiconCandidates": candidates,
        "unknownTermContexts": unknown_contexts,
        "items": validated,
        "surfaceQualityAfter": surface_quality,
    }
    if dry_run:
        return preview

    unknown_sync = checkpoint.sync(
        client, live_lexicon, unknown_terms["new"], contexts=unknown_contexts,
        result_fingerprint=source_fingerprint(preview_utterances))

    backup_correction_file(source_path, directory / SOURCE_BACKUP)
    backup_correction_file(transcript_path, directory / TRANSCRIPT_BACKUP)
    audit_items = []
    for item in validated:
        item = dict(item)
        item["timelineMode"] = apply_text(
            utterances[item["utteranceIndex"]], item["correctedText"])
        audit_items.append(item)
    source["lexicalAuditAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    source["lexicalAuditMethod"] = "independent_windowed_agent_review"
    write_json(source_path, source)
    write_json(transcript_path, _transcript_rows(utterances))
    report = {
        **preview,
        "dryRun": False,
        "appliedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "sourceFingerprintAfter": source_fingerprint(utterances),
        "items": audit_items,
        "backups": {
            "semanticSource": SOURCE_BACKUP,
            "transcript": TRANSCRIPT_BACKUP,
        },
        "lexicon": {
            "source": "feishu_base_unique_source",
            "unknownTermsAdded": unknown_sync["added"],
            "unknownTermsSkippedExisting": unknown_sync["skippedExisting"],
            "unknownTermsReusedOnResume": unknown_sync["reused"],
        },
    }
    duration_ms = max((row["end_time"] for row in utterances), default=0)
    write_review_md(
        utterances,
        Path(manifest.get("sourcePath", "unknown")).name,
        duration_ms,
        str(directory / "语义审阅稿.md"),
    )
    update_manifest(batch_id, status="ok", error=None, artifacts={
        "correctionAuditTask": TASK_JSON,
        "correctionAuditTaskReview": TASK_MD,
        "correctionAuditProposals": PROPOSALS_JSON,
        "correctionAuditReport": REPORT_JSON,
        "correctionAuditLexiconSnapshot": LEXICON_SNAPSHOT,
        "correctionAuditSourceBackup": SOURCE_BACKUP,
        "correctionAuditTranscriptBackup": TRANSCRIPT_BACKUP,
        "correctionAuditCorrections": len(audit_items),
        "correctionAuditWindows": len(reviewed_windows),
    })
    write_json(directory / REPORT_JSON, report)
    checkpoint.path.unlink()
    return report


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="纠错后的独立字词语义漏检复核")
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare", help="生成字词漏错复核任务")
    prepare.add_argument("--job", required=True)
    prepare.add_argument("--window-size", type=int, default=60)
    prepare.add_argument("--context", type=int, default=2)
    apply_cmd = sub.add_parser("apply", help="校验并应用字词漏错复核提案")
    apply_cmd.add_argument("--job", required=True)
    apply_cmd.add_argument("--proposals", default=None)
    apply_cmd.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.command == "prepare":
        task = prepare_task(args.job, args.window_size, args.context)
        print(f"[字词复核准备完成] {task['utteranceCount']} 句 → "
              f"{job_dir(args.job) / TASK_MD}")
        print(f"                 Agent 提案文件 → {job_dir(args.job) / PROPOSALS_JSON}")
        return 0
    report = apply_proposals(args.job, args.proposals, args.dry_run)
    label = "字词复核校验通过" if args.dry_run else "字词复核完成"
    print(f"[{label}] 覆盖 {len(report['reviewedWindows'])} 个窗口，"
          f"应用 {report['appliedCount']} 条字词修正")
    if not args.dry_run:
        print(f"               报告 → {job_dir(args.job) / REPORT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
