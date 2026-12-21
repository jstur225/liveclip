#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Unified publication-text lexicon policy and Feishu backfill tooling.

The Feishu correction lexicon remains the only source of truth.  Generated
copy is rewritten deterministically; human-authored Feishu copy is only
scanned and rejected so an operator's edit is never silently overwritten.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import time
from pathlib import Path

from .config import ensure_utf8_stdout
from .core.job import job_dir, update_manifest
from .core.utils import read_json, write_json
from .correction_lexicon import (
    SCOPED_DISPLAY_TERMS, CorrectionLexiconClient, LexiconSnapshot, scoped_display_replacements,
)
from .ip_profiles import all_ip_names, build_profile_snapshot, normalize_ip_id


REPORT_JSON = "publish-text-report.json"
HISTORY_SCHEMA_VERSION = 1
TITLE_PREFIX_RE = re.compile(
    r"^(?:D\s*\d+|第\s*(?:\d+|[一二三四五六七八九十百]+)\s*(?:条|个)?)\s*[｜|：:]\s*",
    re.IGNORECASE,
)

FEISHU_FIELDS = {
    "标题": "title",
    "视频号短标题": "shortTitle",
    "视频号视频描述": "videoDescription",
    "内容": "content",
    "高光片段": "highlightContent",
}


class PublishTextPolicyError(RuntimeError):
    """Publication copy violates the approved correction lexicon."""


def build_video_description(final_title: str, publish_tags: list[str]) -> str:
    """Assemble final publication fields without generating or rewriting copy."""
    display_title = TITLE_PREFIX_RE.sub("", final_title).strip()
    return f"{display_title}\n{' '.join(publish_tags)}".rstrip()


def load_publish_lexicon(
        client: CorrectionLexiconClient | None = None) -> LexiconSnapshot:
    """Read the current live correction lexicon."""
    return (client or CorrectionLexiconClient.from_config()).fetch()


def active_replacements(snapshot: LexiconSnapshot) -> dict[str, str]:
    """Return only approved, non-identity mappings."""
    return {
        source: target for source, target in snapshot.known.items()
        if source and target and source != target
    }


def rewrite_generated_text(
        text: object, snapshot: LexiconSnapshot, *, field: str = "",
        context: dict | None = None) -> tuple[str, list[dict]]:
    """Rewrite once, longest-source first, without cascading output.

    Approved identity mappings are explicit protection spans.  They take part
    in longest-first selection so a shorter source term cannot rewrite text
    inside a verified phrase, but they do not produce change records.
    """
    original = str(text or "")
    pairs = sorted(snapshot.known.items(),
                   key=lambda item: (-len(item[0]), item[0]))
    if not original:
        return original, []
    scoped = {}
    if snapshot.scoped.keys() & SCOPED_DISPLAY_TERMS:
        lines = original.splitlines(keepends=True)
        offset = 0
        for index, line in enumerate(lines):
            scoped.update({offset + start: pair for start, pair in
                           scoped_display_replacements(lines, index, snapshot).items()})
            offset += len(line)
    if not (pairs or scoped):
        return original, []
    output: list[str] = []
    matches: list[dict] = []
    cursor = 0
    while cursor < len(original):
        selected = next(
            ((source, target) for source, target in pairs
             if original.startswith(source, cursor)),
            None,
        )
        contextual = scoped.get(cursor)
        if contextual and (not selected or len(contextual[0]) >= len(selected[0])):
            selected = contextual
        if selected is None:
            output.append(original[cursor])
            cursor += 1
            continue
        source, target = selected
        output.append(target)
        if source == target:
            cursor += len(source)
            continue
        match = {
            "recognizedTerm": source,
            "correctedTerm": target,
            "sourceStart": cursor,
            "sourceEnd": cursor + len(source),
        }
        if field:
            match["field"] = field
        if context:
            match.update(context)
        matches.append(match)
        cursor += len(source)
    rewritten = "".join(output)
    for match in matches:
        match["before"] = original
        match["after"] = rewritten
    return rewritten, matches


def scan_publish_fields(rows: list[dict], fields: dict[str, str] | list[str] | tuple[str, ...],
                        snapshot: LexiconSnapshot) -> list[dict]:
    """Return every exact source-term hit in the requested row fields."""
    field_map = ({name: name for name in fields}
                 if not isinstance(fields, dict) else fields)
    violations: list[dict] = []
    for row in rows:
        context = {
            "index": int(row.get("index") or 0),
            "recordId": str(row.get("recordId") or ""),
        }
        for label, key in field_map.items():
            before = str(row.get(key) or "")
            after, matches = rewrite_generated_text(
                before, snapshot, field=label, context=context)
            if matches:
                violations.append({
                    **context,
                    "field": label,
                    "key": key,
                    "before": before,
                    "proposedAfter": after,
                    "matches": matches,
                })
    return violations


def assert_human_text_clean(rows: list[dict], snapshot: LexiconSnapshot, *,
                            fields: dict[str, str] | None = None) -> None:
    """Reject human-authoritative copy and report every violation at once."""
    violations = scan_publish_fields(rows, fields or FEISHU_FIELDS, snapshot)
    if not violations:
        return
    details = []
    for item in violations:
        terms = "、".join(
            f"{match['recognizedTerm']}→{match['correctedTerm']}"
            for match in item["matches"])
        record = f" recordId={item['recordId']}" if item["recordId"] else ""
        details.append(
            f"D{item['index']} {item['field']}{record}：{terms}")
    raise PublishTextPolicyError(
        "飞书人工稿仍包含纠错词表识别词，请人工确认修改后重试：\n"
        + "\n".join(details))


def assert_render_plan_clean(plan: list[dict], snapshot: LexiconSnapshot) -> None:
    """Reject any publish copy that escaped into the immutable render plan."""
    flattened: list[dict] = []
    fields: dict[str, str] = {
        "标题": "title",
        "视频号短标题": "shortTitle",
        "视频号视频描述": "videoDescription",
        "高光片段": "highlightContent",
    }
    for item in plan:
        row = {
            "index": item.get("index"),
            "recordId": item.get("recordId"),
            "title": item.get("title"),
            "shortTitle": item.get("shortTitle"),
            "videoDescription": item.get("videoDescription"),
            "highlightContent": item.get("highlightContent"),
        }
        for number, line in enumerate(item.get("titleLines") or [], 1):
            key = f"titleLine{number}"
            row[key] = line
            fields[f"标题排版第{number}行"] = key
        for number, subtitle in enumerate(item.get("approvedSubtitles") or [], 1):
            key = f"subtitle{number}"
            row[key] = (subtitle.get("text") if isinstance(subtitle, dict)
                        else subtitle)
            fields[f"字幕第{number}条"] = key
        flattened.append(row)
    assert_human_text_clean(flattened, snapshot, fields=fields)


def validate_publish_value(field: str, value: object) -> None:
    """Validate constraints that deterministic replacement may invalidate."""
    text = str(value or "").strip()
    if field == "标题":
        visible = TITLE_PREFIX_RE.sub("", text).strip()
        if not visible:
            raise PublishTextPolicyError("标题替换后为空")
        if len(visible) > 20:
            raise PublishTextPolicyError(f"标题替换后超过20字：{visible}")
    elif field == "视频号短标题":
        if not text:
            raise PublishTextPolicyError("视频号短标题替换后为空")
        if len(text) > 8:
            raise PublishTextPolicyError(f"视频号短标题替换后超过8字：{text}")


def apply_approved_content_display_corrections(
        text: str, corrections: list[dict], allowed_mappings: dict[str, str], *,
        index: int = 0) -> tuple[str, list[dict]]:
    """Apply an explicitly approved, batch-scoped spelling correction to generated transcript display copy."""
    output = text
    changes: list[dict] = []
    for correction in corrections:
        source = correction.get("recognizedTerm")
        target = correction.get("correctedTerm")
        expected = correction.get("occurrences")
        context_terms = correction.get("contextTerms")
        if (not isinstance(source, str) or not source or not isinstance(target, str) or not target
                or allowed_mappings.get(source) != target
                or type(expected) is not int or expected <= 0
                or not isinstance(context_terms, list) or not context_terms
                or any(not isinstance(term, str) or not term for term in context_terms)):
            raise PublishTextPolicyError("批次口播显示纠正规则未获当前词表批准或结构无效")
        actual = output.count(source)
        if actual != expected:
            raise PublishTextPolicyError(
                f"D{index} 的批准显示纠正{source}数量变化：预期{expected}处，实际{actual}处")
        lines = output.splitlines(keepends=True)
        changed_lines = []
        occurrences = 0
        for line_no, line in enumerate(lines, 1):
            count = line.count(source)
            if not count:
                continue
            if not any(term.casefold() in line.casefold() for term in context_terms):
                raise PublishTextPolicyError(
                    f"D{index} 的批准显示纠正{source}不在指定语境中")
            updated = line.replace(source, target)
            lines[line_no - 1] = updated
            occurrences += count
            changed_lines.append({"line": line_no, "before": line.rstrip("\r\n"),
                                  "after": updated.rstrip("\r\n")})
        if occurrences != expected:
            raise PublishTextPolicyError(f"D{index} 的批准显示纠正未完整应用")
        output = "".join(lines)
        changes.append({"index": index, "field": "内容", "recognizedTerm": source,
                        "correctedTerm": target, "occurrences": occurrences,
                        "contextTerms": list(context_terms), "lines": changed_lines})
    return output, changes


def normalize_generated_plan_rows(plan: list[dict], rows: list[dict],
                                  snapshot: LexiconSnapshot, *,
                                  approved_content_corrections: list[dict] | None = None,
                                  display_context: dict | None = None
                                  ) -> tuple[list[dict], list[dict], list[dict]]:
    """Normalize all generated publishing metadata before the first Feishu push."""
    normalized_plan = copy.deepcopy(plan)
    normalized_rows = copy.deepcopy(rows)
    changes: list[dict] = []
    plan_by_index = {int(item["index"]): item for item in normalized_plan}
    row_by_index = {int(item["index"]): item for item in normalized_rows}
    if set(plan_by_index) != set(row_by_index):
        raise PublishTextPolicyError("semantic-plan 与 feishu-rows 序号不一致")
    for index in sorted(plan_by_index):
        item = plan_by_index[index]
        row = row_by_index[index]
        title, title_matches = rewrite_generated_text(
            item.get("title"), snapshot, field="标题", context={"index": index})
        short_title, short_matches = rewrite_generated_text(
            item.get("shortTitle"), snapshot, field="视频号短标题",
            context={"index": index})
        tags = []
        tag_matches = []
        for raw_tag in item.get("publishTags") or row.get("publishTags") or []:
            tag, matches = rewrite_generated_text(
                raw_tag, snapshot, field="发布Tag", context={"index": index})
            tags.append(tag)
            tag_matches.extend(matches)
        if len(tags) != len(set(tags)):
            raise PublishTextPolicyError(f"D{index} 词表替换后发布Tag重复")
        validate_publish_value("标题", title)
        validate_publish_value("视频号短标题", short_title)
        display_title = TITLE_PREFIX_RE.sub("", title).strip()
        description = build_video_description(title, tags)
        changes.extend([
            *title_matches, *short_matches, *tag_matches,
        ])
        item["title"] = title
        item["titleLines"] = [display_title]
        item["shortTitle"] = short_title
        item["publishTags"] = tags
        item["videoDescription"] = description
        row["title"] = title
        row["shortTitle"] = short_title
        row["publishTags"] = tags
        row["videoDescription"] = description
        if approved_content_corrections:
            row["content"], content_changes = apply_approved_content_display_corrections(
                str(row.get("content") or ""), approved_content_corrections,
                snapshot.known, index=index)
            changes.extend(content_changes)
        if display_context:
            from .v3_display import render
            for field in ("content", "highlightContent"):
                before = row.get(field)
                if not before:
                    continue
                row[field] = render(before, display_context)
                for line in before.splitlines():
                    if line in display_context:
                        entry = display_context[line]
                        changes.append(dict(index=index, field=field, before=line, after=entry["after"],
                                            utteranceIndex=entry["u"], decisions=entry["decisions"]))

    residuals = scan_publish_fields(
        normalized_rows,
        {"内容": "content", "高光片段": "highlightContent"}, snapshot)
    if residuals and display_context:
        from .v3_display import retained
        for row in residuals:
            row["matches"] = [m for m in row["matches"] if not retained(m, display_context)]
        residuals = [r for r in residuals if r["matches"]]
    if residuals:
        details = "\n".join(
            f"D{x['index']} {x['field']}："
            + "、".join(m["recognizedTerm"] for m in x["matches"])
            for x in residuals)
        raise PublishTextPolicyError(
            "上游字幕/高光仍包含已批准识别词，禁止写飞书：\n" + details)
    return normalized_plan, normalized_rows, changes


def normalize_cover_item(item: dict, snapshot: LexiconSnapshot) -> tuple[dict, list[dict]]:
    """Rewrite every display-copy field used by the local cover pipelines."""
    normalized = copy.deepcopy(item)
    changes: list[dict] = []
    index = int(normalized.get("index") or 0)
    scalar_fields = {
        "title": "封面视频标题",
        "heroLabel": "封面四字主题",
        "topicGlyphs": "封面宫格主题",
        "supportingLine": "封面辅助标题",
        "leading": "封面引导词",
        "rear": "封面后层标题",
        "connector": "封面连接词",
        "mainHook": "封面主钩子",
        "mainTitle": "封面主标题",
        "subtitle": "封面副标题",
        "cornerText": "封面角部主题词",
        "prompt": "封面提示词",
    }
    list_fields = {
        "hookLines": "封面钩子",
        "subtitleLines": "封面标题行",
        "frontLines": "封面前层标题",
    }
    for key, label in scalar_fields.items():
        if key not in normalized:
            continue
        normalized[key], matches = rewrite_generated_text(
            normalized.get(key), snapshot, field=label, context={"index": index})
        changes.extend(matches)
    for key, label in list_fields.items():
        if key not in normalized:
            continue
        values = []
        for value in normalized.get(key) or []:
            rewritten, matches = rewrite_generated_text(
                value, snapshot, field=label, context={"index": index})
            values.append(rewritten)
            changes.extend(matches)
        normalized[key] = values
    if "informationCards" in normalized:
        cards = []
        for number, card in enumerate(normalized.get("informationCards") or [], 1):
            updated = copy.deepcopy(card)
            updated["text"], matches = rewrite_generated_text(
                updated.get("text"), snapshot, field=f"封面信息卡{number}",
                context={"index": index})
            cards.append(updated)
            changes.extend(matches)
        normalized["informationCards"] = cards
    return normalized, changes


def record_job_policy_report(batch_id: str, snapshot: LexiconSnapshot, *,
                             stage: str, changes: list[dict]) -> dict:
    """Append one policy run to a batch audit artifact and pin its fingerprint."""
    path = job_dir(batch_id) / REPORT_JSON
    payload = read_json(path) if path.exists() else {
        "schemaVersion": 1,
        "batchId": batch_id,
        "runs": [],
    }
    payload["publishLexiconFingerprint"] = snapshot.fingerprint
    payload["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    payload["runs"].append({
        "stage": stage,
        "at": payload["updatedAt"],
        "changeCount": len(changes),
        "changes": copy.deepcopy(changes),
    })
    write_json(path, payload)
    update_manifest(batch_id, artifacts={
        "publishTextReport": REPORT_JSON,
        "publishLexiconFingerprint": snapshot.fingerprint,
    })
    return payload


def _text_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "".join(
            item.get("text", "") if isinstance(item, dict) else str(item)
            for item in value)
    if isinstance(value, dict):
        return str(value.get("text", ""))
    return str(value)


def _configured_profiles() -> list[dict]:
    profiles = []
    seen = set()
    for name in all_ip_names():
        profile = build_profile_snapshot(normalize_ip_id(name))
        table_id = profile["feishuTarget"]["selectionTableId"]
        if table_id in seen:
            continue
        seen.add(table_id)
        profiles.append(profile)
    return profiles


def _fetch_table(profile: dict) -> list[dict]:
    from .feishu_sync import _api
    target = profile["feishuTarget"]
    page_token = ""
    records = []
    while True:
        path = (f"/bitable/v1/apps/{target['baseToken']}/tables/"
                f"{target['selectionTableId']}/records?page_size=500")
        if page_token:
            path += f"&page_token={page_token}"
        data = _api("GET", path)
        records.extend(data.get("items") or [])
        page_token = str(data.get("page_token") or "")
        if not page_token:
            break
    return records


def audit_feishu_history(*, output: str | Path,
                         lexicon_client: CorrectionLexiconClient | None = None,
                         profiles: list[dict] | None = None) -> dict:
    """Scan every configured selection table; never write remote state."""
    snapshot = load_publish_lexicon(lexicon_client)
    findings = []
    scanned_records = 0
    scanned_tables = []
    for profile in profiles or _configured_profiles():
        records = _fetch_table(profile)
        scanned_records += len(records)
        scanned_tables.append({
            "ipId": profile["id"],
            "ipName": profile["name"],
            "tableId": profile["feishuTarget"]["selectionTableId"],
            "recordCount": len(records),
        })
        for record in records:
            raw_fields = record.get("fields") or {}
            context = {
                "ipId": profile["id"],
                "ipName": profile["name"],
                "tableId": profile["feishuTarget"]["selectionTableId"],
                "recordId": str(record.get("record_id") or ""),
                "batchId": _text_cell(raw_fields.get("批次")),
                "index": int(raw_fields.get("序号") or 0),
            }
            has_cover = bool(raw_fields.get("封面"))
            for field in FEISHU_FIELDS:
                before = _text_cell(raw_fields.get(field))
                proposed, matches = rewrite_generated_text(
                    before, snapshot, field=field, context=context)
                if not matches:
                    continue
                status = "auto_fixable"
                validation_error = ""
                try:
                    validate_publish_value(field, proposed)
                except PublishTextPolicyError as error:
                    status = "needs_manual_rewrite"
                    validation_error = str(error)
                findings.append({
                    **context,
                    "field": field,
                    "before": before,
                    "proposedAfter": proposed,
                    "manualReplacement": "",
                    "matches": matches,
                    "status": status,
                    "validationError": validation_error,
                    "coverRegenerationRequired": field == "标题" and has_cover,
                })
    report = {
        "schemaVersion": HISTORY_SCHEMA_VERSION,
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "publishLexiconFingerprint": snapshot.fingerprint,
        "tables": scanned_tables,
        "summary": {
            "tables": len(scanned_tables),
            "records": scanned_records,
            "findings": len(findings),
            "autoFixable": sum(x["status"] == "auto_fixable" for x in findings),
            "needsManualRewrite": sum(
                x["status"] == "needs_manual_rewrite" for x in findings),
            "coverRegenerationRequired": sum(
                bool(x["coverRegenerationRequired"]) for x in findings),
        },
        "findings": findings,
    }
    write_json(output, report)
    return report


def _profile_map(profiles: list[dict] | None = None) -> dict[str, dict]:
    return {profile["id"]: profile for profile in (profiles or _configured_profiles())}


def apply_feishu_history(*, report_path: str | Path, yes: bool,
                         lexicon_client: CorrectionLexiconClient | None = None,
                         profiles: list[dict] | None = None,
                         manual_replacements_path: str | Path | None = None) -> dict:
    """Apply one fully resolved audit report with optimistic concurrency checks."""
    if not yes:
        raise PublishTextPolicyError("历史回写必须显式传入 --yes")
    report = read_json(report_path)
    if report.get("schemaVersion") != HISTORY_SCHEMA_VERSION:
        raise PublishTextPolicyError("历史审计报告 schemaVersion 不受支持")
    snapshot = load_publish_lexicon(lexicon_client)
    if report.get("publishLexiconFingerprint") != snapshot.fingerprint:
        raise PublishTextPolicyError("纠错词表在审计后发生变化，请重新生成审计报告")
    profile_by_id = _profile_map(profiles)
    findings = report.get("findings") or []
    if manual_replacements_path is not None:
        manual_payload = read_json(manual_replacements_path)
        if manual_payload.get("publishLexiconFingerprint") != snapshot.fingerprint:
            raise PublishTextPolicyError("人工改写清单与当前纠错词表指纹不一致")
        replacements: dict[tuple[str, str], str] = {}
        for item in manual_payload.get("items") or []:
            key = (str(item.get("recordId") or ""), str(item.get("field") or ""))
            if key in replacements:
                raise PublishTextPolicyError(f"人工改写清单包含重复项：{key}")
            replacements[key] = str(item.get("manualReplacement") or "").strip()
        required = {
            (str(item.get("recordId") or ""), str(item.get("field") or ""))
            for item in findings if item.get("status") == "needs_manual_rewrite"
        }
        if set(replacements) != required:
            missing = sorted(required - set(replacements))
            extra = sorted(set(replacements) - required)
            raise PublishTextPolicyError(
                f"人工改写清单与报告不一致：missing={missing} extra={extra}")
        for item in findings:
            key = (str(item.get("recordId") or ""), str(item.get("field") or ""))
            if key in replacements:
                item["manualReplacement"] = replacements[key]
    desired: dict[tuple[str, str], dict[str, str]] = {}
    expected: dict[tuple[str, str, str], str] = {}
    for item in findings:
        status = str(item.get("status") or "")
        value = (str(item.get("manualReplacement") or "").strip()
                 if status == "needs_manual_rewrite"
                 else str(item.get("proposedAfter") or ""))
        if status == "needs_manual_rewrite" and not value:
            raise PublishTextPolicyError(
                f"{item.get('recordId')} {item.get('field')} 尚未填写 manualReplacement")
        validate_publish_value(str(item.get("field") or ""), value)
        residual, _ = rewrite_generated_text(value, snapshot)
        if residual != value:
            raise PublishTextPolicyError(
                f"{item.get('recordId')} {item.get('field')} 的最终值仍含识别词")
        key = (str(item.get("ipId") or ""), str(item.get("recordId") or ""))
        if key[0] not in profile_by_id or not key[1]:
            raise PublishTextPolicyError("审计报告包含未知 IP 或空 recordId")
        desired.setdefault(key, {})[str(item["field"])] = value
        expected[(key[0], key[1], str(item["field"]))] = str(item.get("before") or "")

    current_by_ip: dict[str, dict[str, dict]] = {}
    for ip_id in sorted({key[0] for key in desired}):
        current_by_ip[ip_id] = {
            str(record.get("record_id") or ""): record
            for record in _fetch_table(profile_by_id[ip_id])
        }
    for (ip_id, record_id), fields in desired.items():
        record = current_by_ip[ip_id].get(record_id)
        if not record:
            raise PublishTextPolicyError(f"远端记录已不存在：{record_id}")
        remote_fields = record.get("fields") or {}
        for field in fields:
            actual = _text_cell(remote_fields.get(field))
            before = expected[(ip_id, record_id, field)]
            if actual != before:
                raise PublishTextPolicyError(
                    f"{record_id} {field} 审计后已被修改，拒绝覆盖")

    from .feishu_sync import _api
    for ip_id in sorted({key[0] for key in desired}):
        profile = profile_by_id[ip_id]
        target = profile["feishuTarget"]
        updates = [
            {"record_id": record_id, "fields": fields}
            for (item_ip, record_id), fields in desired.items()
            if item_ip == ip_id
        ]
        for start in range(0, len(updates), 200):
            _api(
                "POST",
                f"/bitable/v1/apps/{target['baseToken']}/tables/"
                f"{target['selectionTableId']}/records/batch_update",
                {"records": updates[start:start + 200]},
            )

    for ip_id in sorted({key[0] for key in desired}):
        after = {
            str(record.get("record_id") or ""): record
            for record in _fetch_table(profile_by_id[ip_id])
        }
        for (item_ip, record_id), fields in desired.items():
            if item_ip != ip_id:
                continue
            remote_fields = (after.get(record_id) or {}).get("fields") or {}
            for field, value in fields.items():
                if _text_cell(remote_fields.get(field)) != value:
                    raise PublishTextPolicyError(
                        f"{record_id} {field} 写后回读不一致")
                rewritten, _ = rewrite_generated_text(value, snapshot)
                if rewritten != value:
                    raise PublishTextPolicyError(
                        f"{record_id} {field} 写后仍含识别词")
    return {"updatedRecords": len(desired), "updatedFields": len(findings)}


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="全链路发布文案词表治理")
    sub = parser.add_subparsers(dest="command", required=True)
    audit = sub.add_parser("audit-feishu", help="只读审计所有选题表")
    audit.add_argument("--all-ips", action="store_true", required=True)
    audit.add_argument("--output", required=True)
    apply_cmd = sub.add_parser("apply-feishu", help="按已确认报告增量回写")
    apply_cmd.add_argument("--report", required=True)
    apply_cmd.add_argument("--manual-replacements", default=None)
    apply_cmd.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "audit-feishu":
            report = audit_feishu_history(output=args.output)
            print(json.dumps(report["summary"], ensure_ascii=False))
            return 0
        result = apply_feishu_history(
            report_path=args.report, yes=args.yes,
            manual_replacements_path=args.manual_replacements)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except PublishTextPolicyError as error:
        print(f"[发布文案词表] {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
