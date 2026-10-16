#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""飞书纠错词表客户端。

飞书 Base 是纠错词的唯一真源。本模块每次都实时读取三个文本字段：
“识别词”“纠正词”和“上下文”。本地任务文件只是带指纹的批次快照，
不作为后续真源。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Callable

from . import config
from .core.chinese import is_simplified_or_protected, to_simplified


class LexiconError(RuntimeError):
    pass


def _cell_text(value) -> str:
    """把 Base plain-text 单元格的常见返回形状归一为字符串。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return str(value.get("text") or value.get("value") or "").strip()
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("value") or ""))
        return "".join(parts).strip()
    return str(value).strip()


@dataclass(frozen=True)
class LexiconEntry:
    recognized: str
    corrected: str
    context: str
    record_id: str


@dataclass(frozen=True)
class LexiconSnapshot:
    entries: tuple[LexiconEntry, ...]
    fingerprint: str
    fetched_at: str
    revision: int | None
    ignored_blank_rows: int = 0

    @property
    def known(self) -> dict[str, str]:
        return {
            item.recognized: item.corrected
            for item in self.entries
            if item.corrected
        }

    @property
    def pending(self) -> set[str]:
        return {
            item.recognized
            for item in self.entries
            if not item.corrected
        }

    @property
    def recognized_terms(self) -> set[str]:
        return {item.recognized for item in self.entries}

    @property
    def pending_contexts(self) -> dict[str, str]:
        return {
            item.recognized: item.context
            for item in self.entries
            if not item.corrected
        }

    def public_dict(self) -> dict:
        return {
            "version": 2,
            "source": "feishu_base_unique_source",
            "snapshotOnly": True,
            "fetchedAt": self.fetched_at,
            "fingerprint": self.fingerprint,
            "revision": self.revision,
            "ignoredBlankRows": self.ignored_blank_rows,
            "knownCorrections": [
                {"recognizedTerm": key, "correctedTerm": value}
                for key, value in sorted(self.known.items())
            ],
            "pendingTerms": sorted(self.pending),
            "pendingEntries": [
                {"recognizedTerm": key, "context": self.pending_contexts[key]}
                for key in sorted(self.pending)
            ],
        }


def build_snapshot(rows: list[tuple], *,
                   revision: int | None = None,
                   fetched_at: str | None = None) -> LexiconSnapshot:
    """从 (record_id, 识别词, 纠正词, 上下文) 构造去重快照。"""
    selected: dict[str, LexiconEntry] = {}
    blank_rows = 0
    for row in rows:
        if len(row) == 3:  # 兼容旧测试夹具和历史调用
            record_id, raw_recognized, raw_corrected = row
            raw_context = ""
        elif len(row) == 4:
            record_id, raw_recognized, raw_corrected, raw_context = row
        else:
            raise LexiconError("纠错词表行必须包含记录 ID、识别词、纠正词和上下文")
        recognized = _cell_text(raw_recognized)
        corrected = _cell_text(raw_corrected)
        context = _cell_text(raw_context)
        if not recognized:
            blank_rows += 1
            continue
        if recognized != to_simplified(recognized):
            raise LexiconError(f"纠错词表‘识别词’必须为简体：{recognized}")
        if corrected and not is_simplified_or_protected(corrected):
            raise LexiconError(f"纠错词表‘纠正词’必须为简体：{corrected}")
        current = selected.get(recognized)
        candidate = LexiconEntry(recognized, corrected, context, record_id)
        if current is None:
            selected[recognized] = candidate
        elif current.corrected and corrected and current.corrected != corrected:
            raise LexiconError(
                f"纠错词表存在冲突：‘{recognized}’同时对应‘{current.corrected}’和‘{corrected}’")
        elif not current.corrected and corrected:
            selected[recognized] = LexiconEntry(
                recognized, corrected, context or current.context, record_id)
        elif not current.context and context:
            selected[recognized] = LexiconEntry(
                recognized, current.corrected, context, current.record_id)

    entries = tuple(sorted(selected.values(), key=lambda item: item.recognized))
    stable = [(item.recognized, item.corrected, item.context) for item in entries]
    payload = json.dumps(stable, ensure_ascii=False, separators=(",", ":"))
    fingerprint = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return LexiconSnapshot(
        entries=entries,
        fingerprint=fingerprint,
        fetched_at=fetched_at or time.strftime("%Y-%m-%d %H:%M:%S"),
        revision=revision,
        ignored_blank_rows=blank_rows,
    )


Runner = Callable[[list[str]], dict]


class CorrectionLexiconClient:
    def __init__(self, *, base_token: str, table_id: str,
                 recognized_field: str = "识别词", corrected_field: str = "纠正词",
                 context_field: str = "上下文",
                 cli: str = "lark-cli", runner: Runner | None = None):
        if not base_token or not table_id:
            raise LexiconError(
                "未配置纠错词表：需要 CORRECTION_LEXICON_BASE_TOKEN 和 "
                "CORRECTION_LEXICON_TABLE_ID")
        self.base_token = base_token
        self.table_id = table_id
        self.recognized_field = recognized_field
        self.corrected_field = corrected_field
        self.context_field = context_field
        self.cli = cli
        self.runner = runner or self._run_cli

    @classmethod
    def from_config(cls) -> "CorrectionLexiconClient":
        return cls(
            base_token=config.CORRECTION_LEXICON_BASE_TOKEN,
            table_id=config.CORRECTION_LEXICON_TABLE_ID,
            recognized_field=config.CORRECTION_LEXICON_RECOGNIZED_FIELD,
            corrected_field=config.CORRECTION_LEXICON_CORRECTED_FIELD,
            context_field=config.CORRECTION_LEXICON_CONTEXT_FIELD,
            cli=config.LARK_CLI,
        )

    def _run_cli(self, args: list[str]) -> dict:
        # LiveClip has a dedicated Base app.  Never let an installed lark-cli
        # silently select the parent Hermes bot identity for this table.
        if config.FEISHU_APP_ID and config.FEISHU_APP_SECRET:
            return self._run_openapi(args)
        executable = shutil.which(self.cli)
        if executable is None:
            raise LexiconError(
                "无法启动 lark-cli，且未配置可用的飞书应用凭据")
        env = os.environ.copy()
        env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
        env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
        try:
            completed = subprocess.run(
                [executable, *args], capture_output=True, text=True,
                encoding="utf-8", errors="replace", env=env, check=False)
        except OSError as ex:
            raise LexiconError(f"无法启动 lark-cli：{ex}") from None
        raw = completed.stdout.strip() or completed.stderr.strip()
        try:
            envelope = json.loads(raw)
        except json.JSONDecodeError:
            raise LexiconError(
                f"lark-cli 返回不可解析内容（exit={completed.returncode}）") from None
        if completed.returncode != 0 or envelope.get("ok") is not True:
            error = envelope.get("error") or {}
            message = error.get("message") or "未知错误"
            hint = error.get("hint")
            detail = f"飞书纠错词表操作失败：{message}"
            if hint:
                detail += f"；{hint}"
            raise LexiconError(detail)
        return envelope

    @staticmethod
    def _arg_value(args: list[str], name: str, default: str = "") -> str:
        try:
            return args[args.index(name) + 1]
        except (ValueError, IndexError):
            return default

    def _run_openapi(self, args: list[str]) -> dict:
        """Implement the two bounded lexicon operations via project Feishu API."""
        from .feishu_sync import _api

        if "+record-list" in args:
            page_token = ""
            records = []
            while True:
                path = (f"/bitable/v1/apps/{self.base_token}/tables/{self.table_id}"
                        "/records?page_size=500")
                if page_token:
                    path += f"&page_token={page_token}"
                data = _api("GET", path)
                records.extend(data.get("items") or [])
                page_token = data.get("page_token") or ""
                if not page_token:
                    break
            fields = [self.recognized_field, self.corrected_field, self.context_field]
            return {"ok": True, "data": {
                "fields": fields,
                "data": [[(record.get("fields") or {}).get(name) for name in fields]
                         for record in records],
                "record_id_list": [record.get("record_id") for record in records],
                "has_more": False,
                "rev": None,
            }}
        if "+record-upsert" in args:
            raw = self._arg_value(args, "--json")
            try:
                fields = json.loads(raw)
            except json.JSONDecodeError:
                raise LexiconError("纠错词表新增记录 JSON 无效") from None
            data = _api(
                "POST",
                f"/bitable/v1/apps/{self.base_token}/tables/{self.table_id}/records/batch_create",
                {"records": [{"fields": fields}]},
            )
            records = data.get("records") or []
            return {"ok": True, "data": {"record": records[0] if records else {}}}
        raise LexiconError("项目内飞书直连不支持该词表命令")

    def fetch(self) -> LexiconSnapshot:
        rows: list[tuple[str, object, object]] = []
        offset = 0
        revision = None
        while True:
            envelope = self.runner([
                "base", "+record-list",
                "--base-token", self.base_token,
                "--table-id", self.table_id,
                "--field-id", self.recognized_field,
                "--field-id", self.corrected_field,
                "--field-id", self.context_field,
                "--limit", "200",
                "--offset", str(offset),
                "--format", "json",
                "--as", "bot",
            ])
            data = envelope.get("data") or {}
            fields = data.get("fields") or []
            try:
                recognized_index = fields.index(self.recognized_field)
                corrected_index = fields.index(self.corrected_field)
                context_index = fields.index(self.context_field)
            except ValueError:
                raise LexiconError(
                    f"纠错词表字段不匹配，必须存在‘{self.recognized_field}’和"
                    f"‘{self.corrected_field}’和‘{self.context_field}’") from None
            matrix = data.get("data") or []
            record_ids = data.get("record_id_list") or []
            if len(matrix) != len(record_ids):
                raise LexiconError("飞书纠错词表记录与 record_id 数量不一致")
            for record_id, values in zip(record_ids, matrix):
                rows.append((
                    record_id,
                    values[recognized_index],
                    values[corrected_index],
                    values[context_index],
                ))
            revision = data.get("rev", revision)
            if not data.get("has_more"):
                break
            if not matrix:
                raise LexiconError("飞书纠错词表分页异常：has_more=true 但当前页为空")
            offset += len(matrix)
        return build_snapshot(rows, revision=revision)

    def add_unknown_terms(self, terms: list[str], *, contexts: dict[str, str],
                          snapshot: LexiconSnapshot | None = None) -> dict:
        """只创建尚不存在的识别词，并强制同时写入可供人工判断的上下文。"""
        current = snapshot or self.fetch()
        existing = set(current.recognized_terms)
        normalized = []
        for raw in terms:
            term = str(raw).strip()
            if not term or "\n" in term or "\r" in term:
                raise LexiconError("未知识别词不能为空或包含换行")
            if term != to_simplified(term):
                raise LexiconError(f"未知识别词必须为简体：{term}")
            if term not in normalized:
                normalized.append(term)
        added = []
        skipped = []
        for term in normalized:
            if term in existing:
                skipped.append(term)
                continue
            context = str(contexts.get(term) or "").strip()
            if not context:
                raise LexiconError(f"新增未知识别词‘{term}’缺少上下文，拒绝写入飞书")
            self.runner([
                "base", "+record-upsert",
                "--base-token", self.base_token,
                "--table-id", self.table_id,
                "--json", json.dumps(
                    {
                        self.recognized_field: term,
                        self.context_field: context,
                    }, ensure_ascii=False,
                    separators=(",", ":")),
                "--as", "bot",
            ])
            existing.add(term)
            added.append(term)
        return {"added": added, "skippedExisting": skipped}


def main() -> int:
    client = CorrectionLexiconClient.from_config()
    snapshot = client.fetch()
    print(json.dumps({
        "ok": True,
        "knownCorrections": len(snapshot.known),
        "pendingTerms": len(snapshot.pending),
        "ignoredBlankRows": snapshot.ignored_blank_rows,
        "fingerprint": snapshot.fingerprint,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
