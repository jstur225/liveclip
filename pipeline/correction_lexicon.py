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
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Callable
from uuid import UUID, uuid4

from . import config
from .core.chinese import is_simplified_or_protected, to_simplified
from .core.utils import read_json, write_json


WRITE_BATCH_SIZE = 50
SCOPED_APPROVALS = {
    "升水平": ("上升水瓶", "【用户确认】指上升星座时使用「上升水瓶」。"),
    "预ce": ("愈策", "【用户确认】明确指项目自有 App 或其商标时使用「愈策」。"),
    "inner mind": ("INNER MINE", "【用户确认】明确指心礦疗愈珠宝品牌时使用「INNER MINE」。"),
    "新框": ("心礦", "【用户确认】明确指心礦疗愈珠宝品牌时使用「心礦」。"),
    "疗愈的预": ("疗愈的愈", "【用户确认】愈策品牌拆字时使用「疗愈的愈」。"),
    "策略的测": ("策略的策", "【用户确认】愈策品牌拆字时使用「策略的策」。"),
    "侍女座": ("室女座", "【用户确认】明确指十二星座之一时使用「室女座」。"),
    "恢复顺性": ("恢复顺行", "【用户确认】描述行星运行时使用「恢复顺行」。"),
}
_BRAND_ALIASES = {
    "inner mind": re.compile(r"(?<![A-Za-z0-9_])inner[ \t]+mind(?![A-Za-z0-9_])", re.I),
    "新框": re.compile(r"新框"),
}
_BRAND_LABEL = r"(?:心[礦矿](?:疗愈珠宝)?|(?i:INNER MINE))"
_BRAND_BEFORE = re.compile(
    _BRAND_LABEL + r"(?:品牌)?\s*(?:[（(：:]|(?:的(?:英文名|中文名|品牌名)\s*)?(?:是|叫|名为))\s*$")
_BRAND_AFTER = re.compile(r"^\s*[（(]\s*" + _BRAND_LABEL + r"(?:品牌)?\s*[）)]")
_OWNER_BRAND = re.compile(
    r"(?:陈安逸|伊伊老师|依依老师|一依老师)"
    r"(?:的(?:一个)?|(?:现在|最近|刚刚|刚|自己|亲自|目前|新){0,3}"
    r"(?:做|创立|创办|推出|成立|打造)[的了]?(?:一个|一家)?)"
    r"(?:自有|旗下|新的?|线下的?|疗愈珠宝|珠宝|原创|同名|自创)*品牌$")
_NAME_INTRO = re.compile(r"(?:叫(?:作|做)?|名为|名称是|是)\s*[「“\"]?\s*$")
_NAME_END = re.compile(r"^\s*(?:$|[，。；：、！？,.!?」”\"）)]|[啊呢呀哦](?:$|[，。！？]))")
_BRAND_PRODUCTS = re.compile(r"疗愈|珠宝|首饰|颂钵|品牌|门店")
_SUBTITLE_STAMP = re.compile(r"^\[\d{2}:\d{2}:\d{2}(?:\.\d+)?\]\s*")
_APP_SPELLING_TERMS = {"疗愈的预", "策略的测"}
_APP_LABEL = re.compile(r"愈策|预ce|预测(?=\s*(?:小程序|app))", re.I)
_APP_SPELLING = re.compile(
    r"(疗愈的[预愈])[\s，,。；：、]*(策略的[测策])"
    r"(?=$|[\s，,。；：、！？.!?]|策?(?:愈策|预ce|预测))", re.I)
_PLANET_CONTEXT = re.compile(r"(?:水星|金星|火星|木星|土星|天王星|海王星|冥王星|行星)")
_ZODIAC_CONTEXT = re.compile(r"星盘|月运|运势|满月|新月|逆行|顺行|"
                             r"(?:白羊|金牛|双子|巨蟹|狮子|室女|处女|天秤|天蝎|射手|摩羯|水瓶|双鱼)座|"
                             r"(?:上升|太阳)(?:或者(?:是)?\s*(?:上升|太阳))?\s*侍女座|"
                             r"(?:\d{1,2}|[一二三四五六七八九十]+)月(?:是|对(?:于)?)\s*侍女座")
_SERIES_SCOPED_TERMS = _APP_SPELLING_TERMS | {"侍女座", "恢复顺性"}
SCOPED_DISPLAY_TERMS = set(_BRAND_ALIASES) | _SERIES_SCOPED_TERMS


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
    duplicate_terms: frozenset[str] = frozenset()

    @property
    def known(self) -> dict[str, str]:
        return {
            item.recognized: item.corrected
            for item in self.entries
            if item.corrected
        }

    @cached_property
    def scoped(self) -> dict[str, str]:
        return {
            entry.recognized: SCOPED_APPROVALS[entry.recognized][0]
            for entry in self.entries
            if not entry.corrected and entry.recognized in SCOPED_APPROVALS
            and any(line.startswith(SCOPED_APPROVALS[entry.recognized][1])
                    for line in entry.context.splitlines())
        }

    @cached_property
    def rules_fingerprint(self) -> str:
        payload = json.dumps(
            [self.known, self.scoped], ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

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
            "rulesFingerprint": self.rules_fingerprint,
            "revision": self.revision,
            "ignoredBlankRows": self.ignored_blank_rows,
            "knownCorrections": [
                {"recognizedTerm": key, "correctedTerm": value}
                for key, value in sorted(self.known.items())
            ],
            "scopedCorrections": self.scoped,
            "pendingTerms": sorted(self.pending),
            "pendingEntries": [
                {"recognizedTerm": key, "context": self.pending_contexts[key]}
                for key in sorted(self.pending)
            ],
        }


def brand_scoped_replacements(texts: list[str], index: int,
                              lexicon: LexiconSnapshot) -> dict[int, tuple[str, str]]:
    """Locate aliases that are introduced as the brand or immediately repeat its name."""
    rules = lexicon.scoped
    if not _BRAND_ALIASES.keys() & rules.keys():
        return {}

    def without_stamp(text):
        return _SUBTITLE_STAMP.sub("", text)

    def is_named_brand(prefix, suffix, previous):
        if (_BRAND_BEFORE.search(prefix) and _NAME_END.match(suffix)
                or not prefix.strip() and _BRAND_AFTER.match(suffix)):
            return True
        intro = _NAME_INTRO.search(prefix)
        if intro is None or not _NAME_END.match(suffix):
            return False
        before_intro = prefix[:intro.start()].rstrip(" ，,：:")
        if before_intro:
            return bool(_OWNER_BRAND.search(before_intro))
        return bool(_OWNER_BRAND.search(previous.rstrip().rstrip(" ，,。.!！")))

    line = texts[index]
    current = without_stamp(line)
    previous = without_stamp(texts[index - 1]) if index > 0 else ""
    earlier = without_stamp(texts[index - 2]) if index > 1 else ""
    offset = len(line) - len(current)
    replacements = {}
    for alias, pattern in _BRAND_ALIASES.items():
        if alias not in rules:
            continue
        for match in pattern.finditer(current):
            prefix, suffix = current[:match.start()], current[match.end():]
            repeats_name = (not prefix.strip() and suffix.lstrip().startswith(("呢", "啊", "是"))
                            and _BRAND_PRODUCTS.search(suffix))
            if is_named_brand(prefix, suffix, previous) or (
                    repeats_name and any(
                        is_named_brand(previous[:prior.start()], previous[prior.end():], earlier)
                        for prior in pattern.finditer(previous))):
                replacements[offset + match.start()] = (match[0], rules[alias])
    return replacements


def scoped_display_replacements(texts: list[str], index: int,
                                lexicon: LexiconSnapshot) -> dict[int, tuple[str, str]]:
    """Match the locally approved brand, App spelling and astrology rules."""
    rules = lexicon.scoped
    replacements = brand_scoped_replacements(texts, index, lexicon)
    line = texts[index]
    stamp = _SUBTITLE_STAMP.match(line)
    offset = stamp.end() if stamp else 0
    current = line[offset:].rstrip("\r\n")
    terms = {term for term in _SERIES_SCOPED_TERMS & rules.keys() if term in current}
    if not terms:
        return replacements
    nearby = [_SUBTITLE_STAMP.sub("", text).rstrip("\r\n")
              for text in texts[max(0, index - 1):index + 2]]
    context = "\n".join(nearby)
    start = len(nearby[0]) + 1 if index else 0
    if terms & _APP_SPELLING_TERMS and _APP_LABEL.search(context):
        for pair in _APP_SPELLING.finditer(context):
            for group in (1, 2):
                term = pair[group]
                position = pair.start(group) - start
                if term in terms and 0 <= position and position + len(term) <= len(current):
                    replacements[offset + position] = (term, rules[term])
    for term, pattern, supported in (
            ("侍女座", r"侍女座(?![位次席椅舱])",
             _PLANET_CONTEXT.search(context) or _ZODIAC_CONTEXT.search(context)),
            ("恢复顺性", r"恢复顺性(?![情格])", _PLANET_CONTEXT.search(context))):
        if term in terms and supported:
            for match in re.finditer(pattern, current):
                replacements[offset + match.start()] = (term, rules[term])
    return replacements


def build_snapshot(rows: list[tuple], *,
                   revision: int | None = None,
                   fetched_at: str | None = None) -> LexiconSnapshot:
    """从 (record_id, 识别词, 纠正词, 上下文) 构造去重快照。"""
    selected: dict[str, LexiconEntry] = {}
    duplicates = set()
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
        if current is not None:
            duplicates.add(recognized)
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
        duplicate_terms=frozenset(duplicates),
    )


@contextmanager
def lexicon_apply_lock(directory: Path):
    """Serialize formal correction commands that share the jobs directory."""
    with (directory / ".correction-apply.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as ex:
            raise LexiconError("已有正式纠错进程持有词表写入锁，请等待该进程退出") from ex
        yield  # Closing the handle also releases the lock after process termination.


class PendingTermWrite:
    """Persist the validated intent before touching the shared Feishu table."""

    def __init__(self, path: Path, proposal: dict):
        self.path = path
        digest = json.dumps(proposal, ensure_ascii=False, sort_keys=True).encode()
        self.proposal_hash = hashlib.sha256(digest).hexdigest()
        self.rules_only = "lexiconRulesFingerprint" in proposal
        self.expected = (proposal["lexiconRulesFingerprint"] if self.rules_only
                         else proposal.get("lexiconFingerprint"))
        self.plan = read_json(path) if path.exists() else None
        if self.plan is not None and self.plan["proposalHash"] != self.proposal_hash:
            raise LexiconError("正式应用的原提案已变化，不能接续写入")

    @property
    def result_fingerprint(self) -> str | None:
        return self.plan["sourceFingerprintAfter"] if self.plan is not None else None

    def matches(self, snapshot: LexiconSnapshot) -> bool:
        current = snapshot.rules_fingerprint if self.rules_only else snapshot.fingerprint
        return self.expected == current

    def baseline(self, live: LexiconSnapshot) -> LexiconSnapshot:
        if self.plan is None:
            return live
        contexts = self.plan["contexts"]
        found = live.recognized_terms.intersection(contexts)
        pending = live.pending_contexts
        if found & live.duplicate_terms or any(
                pending.get(term) != contexts[term] for term in found):
            raise LexiconError("待确认词回读发现重复、已纠正或上下文变化，不能接续写入")
        baseline = build_snapshot([
            (entry.record_id, entry.recognized, entry.corrected, entry.context)
            for entry in live.entries if entry.recognized not in found
        ])
        if not self.matches(baseline):
            raise LexiconError("飞书词表另有变更，不能接续原提案")
        return baseline

    def sync(self, client, live: LexiconSnapshot, terms: list[str], *,
             contexts: dict[str, str], result_fingerprint: str) -> dict:
        if set(terms) != contexts.keys() or not all(contexts.values()):
            raise LexiconError("待确认词缺少原文上下文")
        if self.plan is None:
            self.plan = {
                "proposalHash": self.proposal_hash,
                "sourceFingerprintAfter": result_fingerprint,
                "operationId": str(uuid4()),
                "contexts": contexts,
            }
            write_json(self.path, self.plan)
        if (contexts != self.plan["contexts"]
                or result_fingerprint != self.result_fingerprint):
            raise LexiconError("正式应用的上下文或字幕结果已变化，不能接续写入")
        if not terms:
            return {"added": [], "skippedExisting": [], "reused": []}
        error = None
        try:
            client.add_unknown_terms(
                terms, contexts=contexts, snapshot=live, operation_id=self.plan["operationId"])
        except LexiconError as ex:
            # The last POST may have committed before the connection was lost.
            error = ex
        confirmed = client.fetch()
        self.baseline(confirmed)
        if not contexts.keys() <= confirmed.recognized_terms:
            if error is not None:
                raise error
            raise LexiconError("飞书待确认词回读不完整，请接续原提案")
        # Every planned term was absent at prepare time, including recovered rows.
        existing = live.recognized_terms
        reused = [term for term in terms if term in existing]
        return {"added": terms, "skippedExisting": [], "reused": reused}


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
        self._default_runner = runner is None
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
        from .feishu_sync import FeishuError, _api

        if "+record-list" in args:
            page_token = ""
            records = []
            while True:
                path = (f"/bitable/v1/apps/{self.base_token}/tables/{self.table_id}"
                        "/records?page_size=500")
                if page_token:
                    path += f"&page_token={page_token}"
                try:
                    data = _api("GET", path)
                except FeishuError as ex:
                    raise LexiconError(f"读取飞书纠错词表失败：{ex}") from None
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

    def _create_batch(self, records: list[dict], token: UUID) -> None:
        from .feishu_sync import FeishuError, _api

        try:
            _api(
                "POST",
                f"/bitable/v1/apps/{self.base_token}/tables/{self.table_id}"
                f"/records/batch_create?client_token={token}",
                {"records": [{"fields": fields} for fields in records]},
            )
        except FeishuError as ex:
            raise LexiconError(f"飞书批量新增待确认词失败：{ex}") from None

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
                          snapshot: LexiconSnapshot | None = None,
                          operation_id: str | None = None) -> dict:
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
        pending = {}
        skipped = []
        for term in normalized:
            if term in existing:
                skipped.append(term)
                continue
            context = str(contexts.get(term) or "").strip()
            if not context:
                raise LexiconError(f"新增未知识别词‘{term}’缺少上下文，拒绝写入飞书")
            pending[term] = {
                self.recognized_field: term,
                self.context_field: context,
            }
        if self._default_runner and config.FEISHU_APP_ID and config.FEISHU_APP_SECRET:
            scope = operation_id or str(uuid4())
            for offset in range(0, len(normalized), WRITE_BATCH_SIZE):
                group = normalized[offset:offset + WRITE_BATCH_SIZE]
                records = [pending[term] for term in group if term in pending]
                if not records:
                    continue
                if operation_id and len(records) != len(group):
                    # A batch create is atomic. A mixed read cannot safely
                    # establish the outcome of the original in-flight request.
                    raise LexiconError("同组待确认词只有部分可见，暂不能重新提交")
                payload = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
                digest = hashlib.sha256(f"{scope}:{payload}".encode()).digest()
                self._create_batch(records, UUID(bytes=digest[:16], version=4))
            return {"added": list(pending), "skippedExisting": skipped}
        for fields in pending.values():
            self.runner([
                "base", "+record-upsert",
                "--base-token", self.base_token,
                "--table-id", self.table_id,
                "--json", json.dumps(fields, ensure_ascii=False, separators=(",", ":")),
                "--as", "bot",
            ])
        return {"added": list(pending), "skippedExisting": skipped}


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
