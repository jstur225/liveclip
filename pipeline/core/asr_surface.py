# -*- coding: utf-8 -*-
"""ASR 字幕表面规范化与质量门禁。

只处理无声的标点和空白，不改有声文字，不改真实字词时间戳。
真实口语复述只报告、不自动删除。
"""
from __future__ import annotations

import re
from typing import Iterable

from .utils import is_punct


_SENTENCE_PUNCT = "，。！？；：、,.!?;:"
_LEADING_SENTENCE_PUNCT_RE = re.compile(rf"^[\s{_SENTENCE_PUNCT}]+")
_REPEATED_SENTENCE_PUNCT_RE = re.compile(rf"[{_SENTENCE_PUNCT}]{{2,}}")
_PUNCT_SPACING_RE = re.compile(rf"\s*([{_SENTENCE_PUNCT}])\s*")
_WHITESPACE_RE = re.compile(r"\s+")
_INTERNAL_STOP_RE = re.compile(r"[。；]")
_ALLOWED_SHORT_SENTENCES = {
    "啊", "嗯", "好", "好的", "对", "对的", "对吧", "是", "是的",
    "没错", "可以", "行", "好吧",
}
_ANONYMOUS_THANKS = {"谢谢xx", "感谢xx"}
_TRANSITION_AFTER_THANKS_RE = re.compile(rf"^\s*(?:好的|好)\s*(?:[{_SENTENCE_PUNCT}]|$)")


class AsrSurfaceQualityError(ValueError):
    """字幕表面质量仍不满足下游处理要求。"""


def _content_text(text: str) -> str:
    return "".join(char for char in str(text or "") if not is_punct(char))


def _collapse_punctuation(cluster: re.Match[str]) -> str:
    value = cluster.group(0)
    # 一个簇只能留下一个句法标记；优先保留语气，再保留停顿层级。
    for candidates, replacement in (
        ("？?", "？"),
        ("！!", "！"),
        ("。.", "。"),
        ("；;", "；"),
        ("：:", "："),
        ("，,", "，"),
        ("、", "、"),
    ):
        if any(mark in value for mark in candidates):
            return replacement
    return ""


def normalize_surface_text(text: str) -> str:
    """规范单句标点；保证所有非标点字符及其顺序完全不变。"""
    original = str(text or "")
    normalized = original
    normalized = _WHITESPACE_RE.sub(" ", normalized).strip()
    # 先去掉标点两侧空白，避免“。 ，”在清空白后才形成遗漏的标点簇。
    normalized = _PUNCT_SPACING_RE.sub(r"\1", normalized).strip()
    normalized = _REPEATED_SENTENCE_PUNCT_RE.sub(
        _collapse_punctuation, normalized)
    normalized = _LEADING_SENTENCE_PUNCT_RE.sub("", normalized)
    normalized = _REPEATED_SENTENCE_PUNCT_RE.sub(
        _collapse_punctuation, normalized).strip()
    if _content_text(original) != _content_text(normalized):
        raise AsrSurfaceQualityError("标点规范化意外改变了有声文字")
    return normalized


def _word_content(words: Iterable[dict]) -> str:
    return "".join(
        char
        for word in words
        for char in str(word.get("text") or "")
        if not is_punct(char)
    )


def suspicious_internal_stop_fragments(text: str) -> list[str]:
    parts = _INTERNAL_STOP_RE.split(text)
    if len(parts) == 1:
        return []
    if text.endswith(("。", "；")):
        if len(parts) == 2:
            return []
        parts = parts[:-1]
    # 句内句号旁的短片可能是错断，也可能是自然停顿。留给字幕复核。
    fragments = [_content_text(part) for part in parts]
    return [
        fragment for index, fragment in enumerate(fragments)
        if 0 < len(fragment) <= 4
        and fragment not in _ALLOWED_SHORT_SENTENCES
        # 昵称缩写为 xx 后，独立致谢仍可在“好／好的”另起话题前结束。
        and not (fragment in _ANONYMOUS_THANKS
                 and index + 1 < len(parts)
                 and _TRANSITION_AFTER_THANKS_RE.match(parts[index + 1]))
    ]


def analyze_asr_surface(utterances: list[dict]) -> dict:
    leading_punctuation = []
    repeated_punctuation = []
    punctuation_only = []
    text_word_mismatches = []
    suspicious_internal_stops = []
    exact_adjacent_repeats = []

    previous_key = ""
    previous_index = -1
    for index, row in enumerate(utterances):
        text = str(row.get("text") or "")
        content = _content_text(text)
        if not content:
            punctuation_only.append(index)
        if _LEADING_SENTENCE_PUNCT_RE.search(text):
            leading_punctuation.append(index)
        if _REPEATED_SENTENCE_PUNCT_RE.search(text):
            repeated_punctuation.append(index)
        words = row.get("words") or []
        if content and _word_content(words) != content:
            text_word_mismatches.append(index)
        suspicious_fragments = suspicious_internal_stop_fragments(text)
        if suspicious_fragments:
            suspicious_internal_stops.append({
                "utteranceIndex": index,
                "text": text,
                "shortFragments": suspicious_fragments,
            })
        if content and previous_key and content == previous_key:
            exact_adjacent_repeats.append({
                "firstUtteranceIndex": previous_index,
                "secondUtteranceIndex": index,
                "text": content,
            })
        previous_key = content
        previous_index = index

    hard_error_count = (
        len(leading_punctuation)
        + len(repeated_punctuation)
        + len(punctuation_only)
        + len(text_word_mismatches)
    )
    return {
        "utteranceCount": len(utterances),
        "passed": hard_error_count == 0,
        "hardErrorCount": hard_error_count,
        "leadingPunctuation": leading_punctuation,
        "repeatedPunctuation": repeated_punctuation,
        "punctuationOnly": punctuation_only,
        "textWordMismatches": text_word_mismatches,
        "suspiciousInternalStops": suspicious_internal_stops,
        "punctuationReviewRequired": bool(suspicious_internal_stops),
        "exactAdjacentRepeats": exact_adjacent_repeats,
        "repeatReviewRequired": bool(exact_adjacent_repeats),
        "readyForTopicSelection": hard_error_count == 0,
    }


def normalize_utterance_surface(
        utterances: list[dict]) -> tuple[list[dict], dict]:
    """清理标点表面并返回新列表和审计报告。"""
    before = analyze_asr_surface(utterances)
    normalized_rows = []
    changes = []
    dropped = []

    for original_index, row in enumerate(utterances):
        original_text = str(row.get("text") or "")
        normalized_text = normalize_surface_text(original_text)
        if not _content_text(normalized_text):
            dropped.append(original_index)
            continue
        words = [
            dict(word) for word in (row.get("words") or [])
            if _content_text(str(word.get("text") or ""))
        ]
        if _word_content(words) != _content_text(normalized_text):
            raise AsrSurfaceQualityError(
                f"U{original_index:04d} 的有声文字与真实字词时间轴不一致")
        normalized = dict(row)
        normalized["text"] = normalized_text
        normalized["words"] = words
        normalized_rows.append(normalized)
        if normalized_text != original_text:
            changes.append({
                "originalUtteranceIndex": original_index,
                "before": original_text,
                "after": normalized_text,
            })

    after = analyze_asr_surface(normalized_rows)
    report = {
        "version": 1,
        "policy": {
            "autoFix": [
                "删除无有声文字的纯标点句段",
                "删除句段开头的悬空句法标点",
                "连续异常标点只保留一个语义最强标记",
                "统一中英文句法标点并清理标点两侧空白",
            ],
            "neverAutoFix": [
                "不删除真实口语复述",
                "不改非标点字符",
                "不改真实字词时间戳",
            ],
        },
        "before": before,
        "after": after,
        "changedUtterances": len(changes),
        "droppedPunctuationOnly": dropped,
        "changes": changes,
    }
    if not after["passed"]:
        raise AsrSurfaceQualityError(
            f"字幕表面规范化后仍有 {after['hardErrorCount']} 个硬错误："
            f"行首标点 {after['leadingPunctuation']}，"
            f"连续异常标点 {after['repeatedPunctuation']}，"
            f"纯标点句段 {after['punctuationOnly']}，"
            f"文字/时间轴不一致 {after['textWordMismatches']}")
    return normalized_rows, report


def require_clean_asr_surface(utterances: list[dict]) -> dict:
    """拦截字幕结构错误，并返回待复核的语义断句疑点。"""
    report = analyze_asr_surface(utterances)
    if not report["readyForTopicSelection"]:
        raise AsrSurfaceQualityError(
            "字幕表面质量未通过："
            f"行首标点 {len(report['leadingPunctuation'])}，"
            f"连续异常标点 {len(report['repeatedPunctuation'])}，"
            f"纯标点句段 {len(report['punctuationOnly'])}，"
            f"文字/时间轴不一致 {len(report['textWordMismatches'])}")
    return report
