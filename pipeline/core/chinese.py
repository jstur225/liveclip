# -*- coding: utf-8 -*-
"""中文文本标准化。"""
from difflib import SequenceMatcher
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


def remap_word_times(row: dict, text: str) -> str:
    """Keep ASR token boundaries. Only replacements spanning tokens need a new group."""
    target = "".join(c for c in text if not is_punct(c))
    words = row.get("words") or []
    tokens = []
    owners = []
    for word in words:
        value = "".join(c for c in word["text"] if not is_punct(c))
        if value:
            owners.extend([len(tokens)] * len(value))
            tokens.append({**word, "text": value})
    original = "".join(t["text"] for t in tokens)
    if len(original) == len(target):
        offset = 0
        for token in tokens:
            size = len(token["text"])
            token["text"] = target[offset:offset + size]
            offset += size
        if tokens != words:
            row.setdefault("originalAsrWords", words)
        row["words"] = tokens
        return "preserved"

    row.setdefault("originalAsrWords", words)
    if not tokens:
        row["words"] = [{"text": target, "start_time": row["start_time"],
                         "end_time": row["end_time"], "timing": "estimated"}] if target else []
        return "rebuilt"

    # Map corrected characters to the original token(s). An insertion with no
    # time of its own shares an anchor rather than shifting every later word.
    groups = []
    for kind, i, j, a, b in SequenceMatcher(None, original, target, autojunk=False).get_opcodes():
        for pos in range(a, b):
            if kind == "equal":
                left = right = owners[i + pos - a]
            elif i == j:
                left = right = owners[max(0, i - 1)]
            else:
                left, right = owners[i], owners[j - 1]
            if groups and left <= groups[-1][1]:
                groups[-1][1] = max(right, groups[-1][1])
                groups[-1][2] += target[pos]
            else:
                groups.append([left, right, target[pos]])
    mapped = []
    for left, right, value in groups:
        token = dict(tokens[left])
        if right != left or token["text"] != value:
            token.update(text=value, end_time=tokens[right]["end_time"], timing="estimated")
        mapped.append(token)
    row["words"] = mapped
    return "rebuilt"


def normalize_utterances_simplified(utterances: list) -> dict:
    """原地统一 utterance 的 text/words 为简体，保留现有时间轴。

    字数变化只重绑局部，原始时间保存在 originalAsrWords。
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

        if remap_word_times(utterance, simplified) == "rebuilt":
            rebuilt_words += 1

    return {
        "changedUtterances": changed_utterances,
        "rebuiltWordTimelines": rebuilt_words,
    }
