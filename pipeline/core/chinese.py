# -*- coding: utf-8 -*-
"""中文文本标准化。"""
from functools import lru_cache

from .utils import is_punct


# 官方品牌字形例外。除这里明确列出的专名外，字幕仍统一转为简体。
PROTECTED_TRADITIONAL_TERMS = ("心中有礦", "心礦")


@lru_cache(maxsize=1)
def _t2s_converter():
    try:
        from opencc import OpenCC
    except ImportError as exc:
        raise RuntimeError(
            "缺少简体转换依赖：请在运行转录的 Python 环境安装 "
            "opencc-python-reimplemented。"
        ) from exc
    return OpenCC("t2s")


def to_simplified(text: str) -> str:
    """把中文繁体字转换为简体字；其他字符保持不变。"""
    return _t2s_converter().convert(str(text or ""))


def to_simplified_preserving_terms(
        text: str, protected_terms=PROTECTED_TRADITIONAL_TERMS) -> str:
    """统一简体，同时精确保留显式批准的品牌字形。"""
    value = str(text or "")
    placeholders = {}
    for index, term in enumerate(protected_terms):
        if not term or term not in value:
            continue
        placeholder = f"\ue000{index}\ue001"
        value = value.replace(term, placeholder)
        placeholders[placeholder] = term
    value = to_simplified(value)
    for placeholder, term in placeholders.items():
        value = value.replace(placeholder, term)
    return value


def is_simplified_or_protected(text: str) -> bool:
    """文本除批准的品牌专名外均为简体。"""
    value = str(text or "")
    return value == to_simplified_preserving_terms(value)


def contains_emoji(text: str) -> bool:
    """Return whether text contains emoji presentation code points.

    The publishing-copy contracts reject emoji instead of silently stripping
    them, so an Agent proposal can be corrected before it reaches Feishu.
    """
    for char in str(text or ""):
        code = ord(char)
        if (
            0x1F000 <= code <= 0x1FAFF
            or 0x2600 <= code <= 0x27BF
            or 0x1F1E6 <= code <= 0x1F1FF
            or code in {0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x3030, 0x303D,
                        0x3297, 0x3299, 0x200D, 0x20E3, 0xFE0F}
        ):
            return True
    return False


def normalize_utterances_simplified(utterances: list) -> dict:
    """原地统一 utterance 的 text/words 为简体，保留现有时间轴。

    正常情况下 OpenCC t2s 不改变字符数量，因此逐字复用原时间戳。
    如果转换后非标点字符数发生变化，则在该句原始起止时间内重建逐字时间戳，
    保证 text 与 words 始终一致。
    """
    changed_utterances = 0
    rebuilt_words = 0

    for utterance in utterances:
        original = str(utterance.get("text", ""))
        simplified = to_simplified_preserving_terms(original)
        if simplified != original:
            changed_utterances += 1
        utterance["text"] = simplified

        words = utterance.get("words")
        if not isinstance(words, list) or not words:
            continue

        content = [ch for ch in simplified if not is_punct(ch)]
        if len(content) == len(words):
            for word, ch in zip(words, content):
                word["text"] = ch
            continue

        rebuilt_words += 1
        start_ms = int(utterance.get("start_time", words[0].get("start_time", 0)))
        end_ms = int(utterance.get("end_time", words[-1].get("end_time", start_ms)))
        duration = max(0, end_ms - start_ms)
        utterance["words"] = [
            {
                "text": ch,
                "start_time": int(start_ms + duration * index / len(content)),
                "end_time": int(start_ms + duration * (index + 1) / len(content)),
            }
            for index, ch in enumerate(content)
        ] if content else []

    return {
        "changedUtterances": changed_utterances,
        "rebuiltWordTimelines": rebuilt_words,
    }
