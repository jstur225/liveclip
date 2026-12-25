#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""飞书人工字幕终稿回读与录制计划编译。

正式路径：
  awaiting_selection → 飞书完整回读 → 严格对齐人工字幕
  → subtitle-approved-plan.json → subtitle_approved

本模块不做语义改写，也不渲染。人工删掉的字幕行会被编译为媒体删除区间；
人工修改的文字保留原句时间，只改变烧录字幕。
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import re
import sys
import time
from collections import defaultdict
from difflib import SequenceMatcher

from .approved_audio import (
    resolve_verified_speech_no_speech_ranges,
    verified_speech_islands,
)
from .config import ensure_utf8_stdout
from .core.job import advance_stage, job_dir, read_manifest
from .core.utils import is_punct, ms_to_clock, read_json, write_json
from .topics_local import ACCOUNTS
from .ip_profiles import profile_for_batch
from .publish_text_policy import (
    PublishTextPolicyError,
    assert_human_text_clean,
    load_publish_lexicon,
    record_job_policy_report,
    rewrite_generated_text,
)
from .title_policy import title_disabled
from .selection_status import KNOWN_STATUSES, PENDING_STATUSES, is_selected_status


LINE_RE = re.compile(r"^\[(\d{2}):([0-5]\d):([0-5]\d)\]\s+(.+?)\s*$")
TITLE_PREFIX_RE = re.compile(
    r"^(?:D\s*\d+|第\s*(?:\d+|[一二三四五六七八九十百]+)\s*(?:条|个)?)\s*[｜|：:]\s*",
    re.IGNORECASE,
)
COMPARE_RE = re.compile(r"[\s，。！？、；：,.!?;:'\"“”‘’（）()\[\]【】《》<>「」『』…—~·]+")
VALID_STATUSES = KNOWN_STATUSES
MIN_APPROVED_DURATION_MS = 1000
NO_HIGHLIGHT_MARKER = "运用视频本身前5秒"
HIGHLIGHT_PENDING_MARKER = "待高光Agent审核"
HIGHLIGHT_SELECTION_JSON = "highlight-selection.json"
MAX_HIGHLIGHT_DURATION_MS = 5000
MAX_RESIDUAL_ISLAND_MS = 150


class SubtitleReadbackError(RuntimeError):
    """飞书人工稿无法无歧义地编译为录制计划。"""


def _fingerprint(value) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _whole_source_partial_edit_authorization(batch_id: str, record_id: str) -> dict | None:
    """Return a record-scoped, user-approved exception for a partial word cut."""
    manifest = read_manifest(batch_id)
    authorization = ((manifest.get("wholeSourcePartialEditAuthorizations") or {})
                     .get(str(record_id)))
    if not isinstance(authorization, dict):
        return None
    binding = manifest.get("renderTask") or {}
    if binding and authorization.get("requestId") != binding.get("requestId"):
        return None
    source_text = str(authorization.get("sourceText") or "").strip()
    approved_text = str(authorization.get("approvedText") or "").strip()
    if (authorization.get("authorizedBy") != "user" or not source_text
            or not approved_text or not authorization.get("requestId")):
        return None
    return authorization


def _clock(hour: str, minute: str, second: str) -> int:
    return int(hour) * 3600 + int(minute) * 60 + int(second)


def parse_approved_content(content: str, *, clip_index: int) -> list[dict]:
    """严格解析 `[HH:MM:SS] 文本`；空白行可忽略，其他格式整条拒绝。"""
    if not isinstance(content, str) or not content.strip():
        raise SubtitleReadbackError(f"D{clip_index} 内容为空，不能生成录制计划")
    parsed = []
    previous_second = -1
    occurrence_by_second = defaultdict(int)
    for line_no, raw in enumerate(content.splitlines(), 1):
        if not raw.strip():
            continue
        match = LINE_RE.fullmatch(raw.strip())
        if not match:
            raise SubtitleReadbackError(
                f"D{clip_index} 第{line_no}行格式错误，必须是 [HH:MM:SS] 文本：{raw[:80]}")
        hour, minute, second, text = match.groups()
        text = text.strip()
        if not text:
            raise SubtitleReadbackError(f"D{clip_index} 第{line_no}行字幕为空")
        source_second = _clock(hour, minute, second)
        if source_second < previous_second:
            raise SubtitleReadbackError(
                f"D{clip_index} 第{line_no}行时间倒序：[{hour}:{minute}:{second}]")
        occurrence_by_second[source_second] += 1
        parsed.append({
            "lineNo": line_no,
            "timestamp": f"{hour}:{minute}:{second}",
            "sourceSecond": source_second,
            "sourceOccurrence": occurrence_by_second[source_second],
            "text": text,
        })
        previous_second = source_second
    if not parsed:
        raise SubtitleReadbackError(f"D{clip_index} 内容没有有效字幕行")
    return parsed


def _compare_text(value: str) -> str:
    return COMPARE_RE.sub("", str(value or "")).lower()


def _similarity(left: str, right: str) -> float:
    a, b = _compare_text(left), _compare_text(right)
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def _match_same_second(lines: list[dict], candidates: list[dict], *,
                       clip_index: int, timestamp: str) -> list[tuple[dict, dict]]:
    """同一秒可能有多句；选择保序且文本最相近的唯一原句子集。"""
    if len(lines) > len(candidates):
        raise SubtitleReadbackError(
            f"D{clip_index} [{timestamp}] 有{len(lines)}行，但原稿同秒只有{len(candidates)}句")
    # The occurrence key is stable only while every same-second row remains.
    # Once an editor deletes one of them, the remaining lines are renumbered by
    # ``parse_approved_content``; blindly matching occurrence 1 would map a kept
    # second source row onto the deleted first row. In that case fall through to
    # the ordered text-similarity matcher below.
    if (len(lines) == len(candidates) and candidates
            and all(item.get("legacyOccurrence") for item in candidates)):
        candidates_by_occurrence = {
            int(item["legacyOccurrence"]): item for item in candidates
        }
        result = []
        for line in lines:
            source = candidates_by_occurrence.get(int(line["sourceOccurrence"]))
            if not source:
                raise SubtitleReadbackError(
                    f"D{clip_index} [{timestamp}] 同秒历史顺序键缺失，无法唯一对应")
            result.append((line, source))
        return result
    if len(lines) == len(candidates):
        return list(zip(lines, candidates))
    if len(candidates) == 1:
        return [(lines[0], candidates[0])]

    # Preserve a unique verbatim source-row match before ignoring punctuation
    # for fuzzy comparison. Question/statement variants can share a second;
    # discarding their punctuation first would erase the remaining identity.
    exact = [picked for picked in itertools.combinations(candidates, len(lines))
             if all(line['text'].strip() == source['text'].strip()
                    for line, source in zip(lines, picked))]
    if len(exact) == 1:
        return list(zip(lines, exact[0]))

    scored = []
    for picked in itertools.combinations(candidates, len(lines)):
        score = sum(_similarity(line["text"], source["text"])
                    for line, source in zip(lines, picked))
        scored.append((score, picked))
    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best = scored[0]
    average = best_score / len(lines)
    if average < 0.35:
        raise SubtitleReadbackError(
            f"D{clip_index} [{timestamp}] 同秒删句后文字变化过大，无法确定保留的是哪一句")
    if len(scored) > 1 and best_score - scored[1][0] < 0.05:
        raise SubtitleReadbackError(
            f"D{clip_index} [{timestamp}] 同秒存在多个近似匹配，无法唯一确定删掉的句子")
    return list(zip(lines, best))


def align_content(parsed: list[dict], utterances: list[dict], *, start: int,
                  end: int, clip_index: int) -> list[dict]:
    """把人工行对齐到候选原始 U 区间；时间戳是定位键，文本只消解同秒歧义。"""
    source_by_second = defaultdict(list)
    for utterance_index in range(start, end + 1):
        row = utterances[utterance_index]
        source_second = int(row.get(
            "legacySourceSecond", int(row["start_time"]) // 1000))
        source_by_second[source_second].append({
            "utteranceIndex": utterance_index,
            "startMs": int(row["start_time"]),
            "endMs": int(row["end_time"]),
            "text": str(row.get("text", "")).strip(),
            "legacyOccurrence": row.get("legacyOccurrence"),
        })

    lines_by_second = defaultdict(list)
    for line in parsed:
        lines_by_second[line["sourceSecond"]].append(line)

    aligned = []
    for source_second, lines in lines_by_second.items():
        candidates = source_by_second.get(source_second, [])
        if not candidates:
            stamp = lines[0]["timestamp"]
            raise SubtitleReadbackError(
                f"D{clip_index} [{stamp}] 在原始 U{start:04d}-U{end:04d} 中找不到对应句；"
                "时间戳是原始句定位键，精修时可以改文字或删整行，"
                "但不能新增时间戳或把一条原始句拆成多行")
        aligned.extend({**source, "approvedText": line["text"],
                        "lineNo": line["lineNo"], "timestamp": line["timestamp"]}
                       for line, source in _match_same_second(
                           lines, candidates, clip_index=clip_index,
                           timestamp=lines[0]["timestamp"]))

    aligned.sort(key=lambda item: item["utteranceIndex"])
    if len(aligned) != len(parsed):
        raise SubtitleReadbackError(f"D{clip_index} 字幕对齐数量不一致")
    # 跨秒顺序也必须与人工行顺序一致。
    by_line = sorted(aligned, key=lambda item: item["lineNo"])
    indexes = [item["utteranceIndex"] for item in by_line]
    if indexes != sorted(indexes) or len(indexes) != len(set(indexes)):
        raise SubtitleReadbackError(f"D{clip_index} 字幕顺序无法唯一对应原始时间轴")
    return aligned


def _ranges(indexes: list[int]) -> list[tuple[int, int]]:
    if not indexes:
        return []
    result = []
    start = previous = indexes[0]
    for value in indexes[1:]:
        if value == previous + 1:
            previous = value
            continue
        result.append((start, previous))
        start = previous = value
    result.append((start, previous))
    return result


def _spoken_characters(value: str) -> list[str]:
    return [char for char in str(value or "") if not is_punct(char)]


def _timed_characters(utterance: dict) -> list[dict]:
    """把 SenseVoice word token 展开到字符级时间；多字 token 在自身区间内等分。"""
    result = []
    for word_index, word in enumerate(utterance.get("words") or []):
        characters = _spoken_characters(word.get("text", ""))
        if not characters:
            continue
        start_ms = int(word["start_time"])
        end_ms = int(word["end_time"])
        if end_ms <= start_ms:
            continue
        width = (end_ms - start_ms) / len(characters)
        for character_index, character in enumerate(characters):
            result.append({
                "text": character,
                "wordIndex": word_index,
                "startMs": round(start_ms + character_index * width),
                "endMs": round(start_ms + (character_index + 1) * width),
            })
    return result


def _allocate_unique_utterance_indexes(raw_indexes: list[int], *, start: int,
                                       end: int, clip_index: int) -> list[int]:
    """Choose stable, increasing subtitle identities near their timed source text."""
    if len(raw_indexes) > end - start + 1:
        raise SubtitleReadbackError(
            f"D{clip_index} 终稿有 {len(raw_indexes)} 行，但新时间轴只有 "
            f"{end - start + 1} 个可用语义句，无法安全重绑")
    allocated = []
    for position, raw in enumerate(raw_indexes):
        lower = start + position
        upper = end - (len(raw_indexes) - position - 1)
        if allocated:
            lower = max(lower, allocated[-1] + 1)
        allocated.append(max(lower, min(int(raw), upper)))
    return allocated


def align_authoritative_content(parsed: list[dict], utterances: list[dict], *,
                                start: int, end: int,
                                clip_index: int,
                                speech_activity: dict | None = None,
                                ) -> tuple[list[dict], list[dict], dict]:
    """Rebind an immutable human transcript onto a fresh word-timed ASR stream.

    The Feishu text and its line order remain byte-for-byte authoritative.  The
    new ASR contributes only character timing.  A single global monotonic diff
    is used so old line breaks may cross new utterance boundaries and omitted
    source speech remains an auditable media deletion.
    """
    timed = []
    no_speech = (speech_activity or {}).get("noSpeechRanges") or []
    for utterance_index in range(start, end + 1):
        utterance = utterances[utterance_index]
        chars = _timed_characters(utterance)
        if not chars:
            raise SubtitleReadbackError(
                f"D{clip_index} U{utterance_index:04d} 缺少真实字级时间，不能自动重绑终稿")
        overlaps = [
            {"startMs": max(int(utterance["start_time"]), int(item["startMs"])),
             "endMs": min(int(utterance["end_time"]), int(item["endMs"]))}
            for item in no_speech
            if int(item["endMs"]) > int(utterance["start_time"])
            and int(item["startMs"]) < int(utterance["end_time"])
        ]
        overlaps = [item for item in overlaps if item["endMs"] > item["startMs"]]
        if overlaps:
            speech_spans = _subtract_time_ranges(
                int(utterance["start_time"]), int(utterance["end_time"]), overlaps)
            if speech_spans:
                total_ms = sum(item["endMs"] - item["startMs"] for item in speech_spans)
                ideal = [len(chars) * (item["endMs"] - item["startMs"]) / total_ms
                         for item in speech_spans]
                counts = [int(value) for value in ideal]
                for _fraction, span_index in sorted(
                        ((ideal[i] - counts[i], i) for i in range(len(ideal))),
                        reverse=True)[:len(chars) - sum(counts)]:
                    counts[span_index] += 1
                rebuilt, cursor = [], 0
                for span, count in zip(speech_spans, counts):
                    if count <= 0:
                        continue
                    width = (span["endMs"] - span["startMs"]) / count
                    for offset in range(count):
                        rebuilt.append({
                            **chars[cursor + offset],
                            "startMs": round(span["startMs"] + offset * width),
                            "endMs": round(span["startMs"] + (offset + 1) * width),
                        })
                    cursor += count
                if len(rebuilt) == len(chars):
                    chars = rebuilt
        timed.extend({**item, "utteranceIndex": utterance_index} for item in chars)
    source_chars = [item["text"] for item in timed]
    approved_chars = []
    target_ranges = []
    for line in parsed:
        line_chars = _spoken_characters(line["text"])
        if not line_chars:
            raise SubtitleReadbackError(
                f"D{clip_index} 第{line['lineNo']}行没有可对齐的正文字符")
        target_start = len(approved_chars)
        approved_chars.extend(line_chars)
        target_ranges.append((target_start, len(approved_chars)))

    matcher = SequenceMatcher(None, source_chars, approved_chars, autojunk=False)
    similarity = matcher.ratio()
    if similarity < 0.55:
        raise SubtitleReadbackError(
            f"D{clip_index} 飞书终稿与新转录整体相似度仅 {similarity:.1%}，"
            "低于自动重绑安全线，已停止该条")
    opcodes = matcher.get_opcodes()
    mapped = []
    raw_indexes = []
    previous_end = 0
    for line, (target_start, target_end) in zip(parsed, target_ranges):
        source_start = _map_sequence_boundary_right(
            opcodes, target_start, len(source_chars))
        source_end = _map_sequence_boundary(opcodes, target_end, len(source_chars))
        source_start = max(previous_end, min(source_start, len(timed) - 1))
        source_end = min(len(timed), max(source_start + 1, source_end))
        first, last = timed[source_start], timed[source_end - 1]
        start_delta_ms = abs(int(line["sourceSecond"]) * 1000 - int(first["startMs"]))
        if start_delta_ms > 8000:
            raise SubtitleReadbackError(
                f"D{clip_index} [{line['timestamp']}] 自动定位偏差 "
                f"{start_delta_ms / 1000:.2f} 秒，超过安全线，已停止该条")
        raw_indexes.append(int(first["utteranceIndex"]))
        mapped.append({
            "approvedText": line["text"],
            "lineNo": line["lineNo"],
            "timestamp": line["timestamp"],
            "startMs": int(first["startMs"]),
            "endMs": int(last["endMs"]),
            "sourceText": "".join(source_chars[source_start:source_end]),
            "sourceCharRange": [source_start, source_end - 1],
            "timestampDeltaMs": start_delta_ms,
        })
        previous_end = source_end

    identities = _allocate_unique_utterance_indexes(
        raw_indexes, start=start, end=end, clip_index=clip_index)
    for item, utterance_index in zip(mapped, identities):
        item["utteranceIndex"] = utterance_index

    removals = []
    for operation, source_start, source_end, _target_start, _target_end in opcodes:
        if operation != "delete" or source_end <= source_start:
            continue
        first, last = timed[source_start], timed[source_end - 1]
        start_ms = int(first["startMs"])
        end_ms = int(last["endMs"])
        if (source_start == 0
                or timed[source_start - 1]["utteranceIndex"] != first["utteranceIndex"]):
            start_ms = int(utterances[first["utteranceIndex"]]["start_time"])
        if (source_end == len(timed)
                or timed[source_end]["utteranceIndex"] != last["utteranceIndex"]):
            end_ms = int(utterances[last["utteranceIndex"]]["end_time"])
        removals.append({
            "startMs": start_ms,
            "endMs": end_ms,
            "sourceText": "".join(source_chars[source_start:source_end]),
            "globalSourceCharRange": [source_start, source_end - 1],
            "utteranceIndex": int(first["utteranceIndex"]),
            "reason": "飞书人工终稿相对新转录删除的文字，对应音视频同步删除",
        })
    removals = _merge_time_ranges(removals)
    audit = {
        "mode": "authoritative-text-fresh-timing",
        "similarity": round(similarity, 6),
        "sourceCharacterCount": len(source_chars),
        "approvedCharacterCount": len(approved_chars),
        "maxTimestampDeltaMs": max(item["timestampDeltaMs"] for item in mapped),
    }
    return mapped, removals, audit


def _uses_legacy_dummy_timing(utterance: dict) -> bool:
    """Recognize the whole-utterance placeholder used by legacy imports.

    A single token that repeats a multi-character utterance and spans its exact
    boundaries contains no real character alignment. Treating the proportional
    expansion performed by ``_timed_characters`` as precise would make an inline
    deletion cut arbitrary audio.
    """
    if utterance.get("legacySourceSecond") is None:
        return False
    words = utterance.get("words") or []
    if len(words) != 1:
        return False
    word = words[0]
    source_chars = _spoken_characters(utterance.get("text"))
    word_chars = _spoken_characters(word.get("text"))
    return (
        len(source_chars) > 1
        and source_chars == word_chars
        and int(word.get("start_time", -1)) == int(utterance.get("start_time", -2))
        and int(word.get("end_time", -1)) == int(utterance.get("end_time", -2))
    )


def _merge_time_ranges(ranges: list[dict], *, max_gap_ms: int = 25) -> list[dict]:
    merged = []
    for item in sorted(ranges, key=lambda value: value["startMs"]):
        previous = merged[-1] if merged else None
        key = "globalSourceCharRange" if "globalSourceCharRange" in item else "sourceCharRange"
        consecutive = (not previous or key not in item or key not in previous
                       or item[key][0] <= previous[key][1] + 1)
        if previous and consecutive and item["startMs"] <= previous["endMs"] + max_gap_ms:
            previous["endMs"] = max(previous["endMs"], item["endMs"])
            if key in item and key in previous:
                previous[key] = [previous[key][0], max(previous[key][1], item[key][1])]
            previous["sourceText"] += item.get("sourceText", "")
        else:
            merged.append(dict(item))
    return merged


def _map_sequence_boundary(opcodes: list[tuple], target_position: int,
                           source_length: int) -> int:
    """把目标序列边界单调投影回源序列；用于遗留人工基线的删字意图。"""
    for _operation, source_start, source_end, target_start, target_end in opcodes:
        if target_position < target_start:
            return source_start
        if target_start <= target_position <= target_end:
            if target_end == target_start:
                return source_start
            fraction = (target_position - target_start) / (target_end - target_start)
            return round(source_start + fraction * (source_end - source_start))
    return source_length


def _map_sequence_boundary_right(opcodes: list[tuple], target_position: int,
                                 source_length: int) -> int:
    """Right-biased boundary projection for the start after an omitted span."""
    candidates = []
    for _operation, source_start, source_end, target_start, target_end in opcodes:
        if target_start <= target_position <= target_end:
            if target_end == target_start:
                candidates.append(source_end)
            else:
                fraction = (target_position - target_start) / (target_end - target_start)
                candidates.append(round(source_start + fraction * (source_end - source_start)))
        elif target_position < target_start and not candidates:
            return source_start
    return max(candidates) if candidates else source_length


def _analyze_legacy_inline_edit(source: dict, approved_text: str, *,
                                clip_index: int, utterance_index: int) -> dict:
    """旧人工基线决定删字意图；替换/新增只改字幕，不删媒体。"""
    timed = _timed_characters(source)
    source_chars = [item["text"] for item in timed]
    baseline_chars = _spoken_characters(source.get("legacyBaselineText"))
    approved_chars = _spoken_characters(approved_text)
    intent = SequenceMatcher(None, baseline_chars, approved_chars, autojunk=False)
    intended_deletions = [
        (baseline_start, baseline_end)
        for operation, baseline_start, baseline_end, _approved_start, _approved_end
        in intent.get_opcodes()
        if operation == "delete"
    ]
    has_text_correction = any(
        operation in {"replace", "insert"}
        for operation, *_rest in intent.get_opcodes()
    ) or source_chars != baseline_chars
    if not intended_deletions:
        return {"removals": [], "hasTextCorrection": has_text_correction}
    if not timed:
        raise SubtitleReadbackError(
            f"D{clip_index} U{utterance_index:04d} 缺少真实字级时间，不能处理旧稿删字")
    mapping = SequenceMatcher(None, source_chars, baseline_chars, autojunk=False)
    opcodes = mapping.get_opcodes()
    removals, unmapped_deletions = [], []
    for baseline_start, baseline_end in intended_deletions:
        source_start = _map_sequence_boundary(opcodes, baseline_start, len(source_chars))
        source_end = _map_sequence_boundary(opcodes, baseline_end, len(source_chars))
        if source_end <= source_start or source_start >= len(timed):
            deleted_text = "".join(baseline_chars[baseline_start:baseline_end])
            unmapped_deletions.append({
                "legacyDeletedText": deleted_text,
                "reason": "旧ASR基线文字在真实字级时间中不存在；不切媒体",
            })
            continue
        source_end = min(source_end, len(timed))
        first, last = timed[source_start], timed[source_end - 1]
        removals.append({
            "startMs": (int(source["start_time"]) if source_start == 0
                        else first["startMs"]),
            "endMs": (int(source["end_time"]) if source_end == len(source_chars)
                      else last["endMs"]),
            "sourceText": "".join(source_chars[source_start:source_end]),
            "sourceCharRange": [source_start, source_end - 1],
            "legacyDeletedText": "".join(
                baseline_chars[baseline_start:baseline_end]),
        })
    return {
        "removals": _merge_time_ranges(removals),
        "unmappedLegacyDeletions": unmapped_deletions,
        "hasTextCorrection": has_text_correction,
    }


def _display_alias_timing(source, timed, approved_text, lexicon):
    """A shorter approved spelling carries the original alias's full audio span."""
    text = source["text"]
    _, matches = rewrite_generated_text(text, lexicon)
    for match in reversed(matches):
        original = _spoken_characters(match["recognizedTerm"])
        replacement = _spoken_characters(match["correctedTerm"])
        if not 0 < len(replacement) < len(original) or match["correctedTerm"] not in approved_text:
            continue
        start = len(_spoken_characters(text[:match["sourceStart"]]))
        end = start + len(original)
        span = timed[start:end]
        if [part["text"] for part in span] != original:
            raise SubtitleReadbackError("批准词表的短写法无法对齐原始逐字时间")
        left, right = span[0]["startMs"], span[-1]["endMs"]
        width = (right - left) / len(replacement)
        timed[start:end] = [
            {"text": char, "startMs": round(left + offset * width),
             "endMs": round(left + (offset + 1) * width)}
            for offset, char in enumerate(replacement)
        ]
    return timed


def analyze_inline_edit(source: dict, approved_text: str, *, clip_index: int,
                        utterance_index: int, display_lexicon=None) -> dict:
    """区分字幕替换与行内删除；仅 `delete` 操作会剪对应逐字媒体区间。"""
    if source.get("legacyBaselineText") is not None:
        return _analyze_legacy_inline_edit(
            source, approved_text, clip_index=clip_index,
            utterance_index=utterance_index)
    timed = _timed_characters(source)
    if display_lexicon is not None and approved_text != source["text"]:
        timed = _display_alias_timing(source, timed, approved_text, display_lexicon)
    source_chars = [item["text"] for item in timed]
    approved_chars = _spoken_characters(approved_text)
    source_spoken = "".join(source_chars)
    approved_spoken = "".join(approved_chars)
    if source_spoken == approved_spoken:
        return {"removals": [], "hasTextCorrection": source["text"].strip() != approved_text.strip()}
    if not timed:
        raise SubtitleReadbackError(
            f"D{clip_index} U{utterance_index:04d} 缺少逐字时间，不能安全处理行内修改")
    if not approved_spoken:
        raise SubtitleReadbackError(
            f"D{clip_index} U{utterance_index:04d} 只剩标点；如需删除整句请连时间轴整行删除")

    matcher = SequenceMatcher(None, source_chars, approved_chars, autojunk=False)
    opcodes = matcher.get_opcodes()
    if (_uses_legacy_dummy_timing(source)
            and any(operation == "delete" for operation, *_rest in opcodes)):
        raise SubtitleReadbackError(
            f"D{clip_index} U{utterance_index:04d} 只有 legacy 全句占位时间，"
            "不能安全定位行内删字；请删除整行，或先重跑带真实词级时间的转录")
    removals = []
    has_text_correction = False
    for operation, source_start, source_end, approved_start, approved_end in opcodes:
        if operation == "delete":
            first = timed[source_start]
            last = timed[source_end - 1]
            removals.append({
                "startMs": (int(source["start_time"]) if source_start == 0
                            else first["startMs"]),
                "endMs": (int(source["end_time"]) if source_end == len(source_chars)
                          else last["endMs"]),
                "sourceText": "".join(source_chars[source_start:source_end]),
                "sourceCharRange": [source_start, source_end - 1],
            })
        elif operation in {"replace", "insert"}:
            has_text_correction = True
    removals = _merge_time_ranges(removals)
    return {"removals": removals, "hasTextCorrection": has_text_correction}


def _merge_cleanup_ranges(ranges: list[dict], *,
                          protected_speech: list[dict] | None = None) -> list[dict]:
    """Mirror the renderer's merge + tiny-island bridge for preflight checks."""
    merged = []
    for raw in sorted(ranges, key=lambda item: int(item["startMs"])):
        item = {
            **raw,
            "startMs": int(raw["startMs"]),
            "endMs": int(raw["endMs"]),
            "hasNoSpeechEvidence": bool(raw.get("hasNoSpeechEvidence")),
        }
        if item["endMs"] <= item["startMs"]:
            continue
        previous = merged[-1] if merged else None
        if previous and item["startMs"] <= previous["endMs"]:
            previous["endMs"] = max(previous["endMs"], item["endMs"])
            previous["hasNoSpeechEvidence"] = (
                previous["hasNoSpeechEvidence"] or item["hasNoSpeechEvidence"])
        else:
            merged.append(item)

    bridged = []
    for item in merged:
        previous = bridged[-1] if bridged else None
        gap_ms = item["startMs"] - previous["endMs"] if previous else None
        gap_contains_speech = bool(previous and any(
            min(item["startMs"], int(span["endMs"]))
            > max(previous["endMs"], int(span["startMs"]))
            for span in protected_speech or []
        ))
        if (previous and 0 <= gap_ms <= MAX_RESIDUAL_ISLAND_MS
                and not gap_contains_speech
                and (previous["hasNoSpeechEvidence"]
                     or item["hasNoSpeechEvidence"])):
            previous["endMs"] = max(previous["endMs"], item["endMs"])
            previous["hasNoSpeechEvidence"] = True
            previous["bridgedGapMs"] = gap_ms
        else:
            bridged.append(item)
    return bridged


def _covered_duration(start_ms: int, end_ms: int, ranges: list[dict]) -> int:
    return sum(
        max(0, min(end_ms, int(item["endMs"]))
            - max(start_ms, int(item["startMs"])))
        for item in ranges
    )


def validate_approved_subtitle_survival(*, clip_index: int,
                                        approved_subtitles: list[dict],
                                        removal_ranges: list[dict],
                                        speech_activity: dict | None) -> None:
    """Reject approved rows that deterministic cleanup would fully consume."""
    if not speech_activity:
        return
    effective_no_speech, _ = resolve_verified_speech_no_speech_ranges(
        speech_activity.get("noSpeechRanges") or [], approved_subtitles,
        speech_activity.get("speechSegments") or [])
    no_speech = [{
        **item,
        "hasNoSpeechEvidence": True,
    } for item in effective_no_speech]
    body_start = min(int(row["sourceStartMs"]) for row in approved_subtitles)
    body_end = max(int(row["sourceEndMs"]) for row in approved_subtitles)
    protected_speech = verified_speech_islands(
        speech_activity.get("speechSegments") or [],
        body_start=body_start, body_end=body_end)
    cleanup = _merge_cleanup_ranges(
        [*removal_ranges, *no_speech], protected_speech=protected_speech)
    for subtitle in approved_subtitles:
        start_ms = int(subtitle["sourceStartMs"])
        end_ms = int(subtitle["sourceEndMs"])
        duration_ms = end_ms - start_ms
        if duration_ms <= 0:
            continue
        no_speech_ms = _covered_duration(start_ms, end_ms, no_speech)
        utterance_index = int(subtitle["utteranceIndex"])
        if duration_ms < 300 and no_speech_ms / duration_ms >= 0.9:
            raise SubtitleReadbackError(
                f"D{clip_index} U{utterance_index:04d} 仅 {duration_ms}ms，且至少90%位于"
                "无语音区间，疑似静音幻听；请从终稿删除该行后重试")
        if _covered_duration(start_ms, end_ms, cleanup) >= duration_ms:
            bridge = next((item for item in cleanup
                           if item.get("bridgedGapMs") is not None
                           and int(item["startMs"]) <= start_ms
                           and int(item["endMs"]) >= end_ms), None)
            detail = (f"（{bridge['bridgedGapMs']}ms 残留岛被桥接）"
                      if bridge else "")
            raise SubtitleReadbackError(
                f"D{clip_index} U{utterance_index:04d} 的批准字幕会被无语音/人工删除"
                f"清理全部吞掉{detail}；请删除该行或调整相邻删句")


def _subtract_time_ranges(start_ms: int, end_ms: int, removals: list[dict]) -> list[dict]:
    cursor = start_ms
    spans = []
    for removal in sorted(removals, key=lambda item: item["startMs"]):
        removal_start = max(start_ms, int(removal["startMs"]))
        removal_end = min(end_ms, int(removal["endMs"]))
        if removal_end <= cursor:
            continue
        if removal_start > cursor:
            spans.append({"startMs": cursor, "endMs": removal_start})
        cursor = max(cursor, removal_end)
    if cursor < end_ms:
        spans.append({"startMs": cursor, "endMs": end_ms})
    return [span for span in spans if span["endMs"] > span["startMs"]]


def _snapshot_rows(rows: list[dict]) -> list[dict]:
    return [{
        "index": int(row.get("index", 0)),
        "recordId": str(row.get("recordId") or ""),
        "title": str(row.get("title") or ""),
        "shortTitle": str(row.get("shortTitle") or ""),
        "videoDescription": str(row.get("videoDescription") or ""),
        "content": str(row.get("content") or ""),
        "status": str(row.get("status") or "待选"),
        "account": list(row.get("account") or []),
        "highlightContent": str(row.get("highlightContent") or ""),
    } for row in rows]


def readback_fingerprint(rows: list[dict]) -> str:
    return _fingerprint(_snapshot_rows(rows))


def _validate_publish_metadata(index: int, display_title: str,
                               short_title: str, video_description: str) -> None:
    """Fail closed when independently edited publishing fields drift apart."""
    if not short_title or "\n" in short_title or "\r" in short_title:
        raise SubtitleReadbackError(f"D{index} 视频号短标题为空或包含换行")
    if len(short_title) > 8:
        raise SubtitleReadbackError(f"D{index} 视频号短标题超过8字")
    lines = video_description.splitlines()
    if not lines or not lines[0].strip():
        raise SubtitleReadbackError(f"D{index} 视频号视频描述第一行为空")
    if display_title and lines[0].strip() != display_title:
        raise SubtitleReadbackError(
            f"D{index} 标题已改为“{display_title}”，但视频号视频描述第一行仍为"
            f"“{lines[0].strip()}”；请同步检查标题、短标题、描述和封面文案")


def _compile_highlight_choice(row: dict, aligned: list[dict],
                              utterances: list[dict], *, clip_index: int,
                              body_start_index: int, locked_hook: dict | None = None,
                              batch_id: str | None = None) -> dict:
    """把飞书“高光片段”编译为最终 hook；该字段是渲染时的唯一事实来源。"""
    content = str(row.get("highlightContent") or "").strip()
    if content == NO_HIGHLIGHT_MARKER:
        return {
            "mode": "body_opening",
            "highlightContent": content,
            "hook": None,
        }
    if not content or content == HIGHLIGHT_PENDING_MARKER:
        raise SubtitleReadbackError(
            f"D{clip_index} 高光片段尚未确认，必须选择高光或“{NO_HIGHLIGHT_MARKER}”")

    if locked_hook and "quote" in locked_hook:
        from .clip_hooks import HookError, highlight_text, normalize_hook
        try:
            checked = normalize_hook(locked_hook, body_start_index,
                                     len(utterances)-1, utterances)
        except HookError as error:
            raise SubtitleReadbackError(f"D{clip_index} 原话短句高光无效：{error}") from None
        auto = None
        if batch_id is not None:
            from .subtitle_resolution import approved_highlight
            auto = approved_highlight(batch_id, row, checked, utterances)
        if content == highlight_text(checked, utterances) or auto is not None:
            source_index = checked["startUtteranceIndex"]
            # Only retain a previously audited phrase while its full source row
            # survives unchanged. Human edits must be explicitly re-aligned.
            matched = [item for item in aligned if int(item["utteranceIndex"]) == source_index
                       and item["approvedText"].strip() == (auto["bodyText"] if auto else utterances[source_index]["text"]).strip()
                       and int(item["startMs"]) <= checked["sourceStartMs"]
                       and int(item["endMs"]) >= checked["sourceEndMs"]]
            if len(matched) != 1:
                raise SubtitleReadbackError(f"D{clip_index} 短句高光原文已被人工修改或删除，需重新选择")
            return {"mode": "highlight", "highlightContent": content, "hook": checked}

    parsed = parse_approved_content(content, clip_index=clip_index)
    if not 1 <= len(parsed) <= 3:
        raise SubtitleReadbackError(f"D{clip_index} 高光必须包含连续1~3行字幕")
    matched = []
    used_lines = set()
    for line in parsed:
        candidates = [item for item in aligned
                      if item["timestamp"] == line["timestamp"]
                      and item["approvedText"].strip() == line["text"]
                      and int(item["lineNo"]) not in used_lines]
        if len(candidates) != 1:
            raise SubtitleReadbackError(
                f"D{clip_index} 高光必须逐字对应飞书终稿中的唯一字幕行")
        matched.append(candidates[0])
        used_lines.add(int(candidates[0]["lineNo"]))
    line_numbers = [int(item["lineNo"]) for item in matched]
    if line_numbers != list(range(line_numbers[0], line_numbers[-1] + 1)):
        raise SubtitleReadbackError(f"D{clip_index} 高光必须是终稿中的连续1~3行")
    indexes = [int(item["utteranceIndex"]) for item in matched]
    if indexes != list(range(indexes[0], indexes[-1] + 1)):
        raise SubtitleReadbackError(f"D{clip_index} 高光必须是原时间轴连续1~3句")
    duration_ms = int(matched[-1]["endMs"]) - int(matched[0]["startMs"])
    if duration_ms > MAX_HIGHLIGHT_DURATION_MS:
        raise SubtitleReadbackError(
            f"D{clip_index} 高光实际时长 {duration_ms / 1000:.2f} 秒，不能超过5秒")
    body_start_ms = int(utterances[body_start_index]["start_time"])
    if int(matched[0]["startMs"]) - body_start_ms < MAX_HIGHLIGHT_DURATION_MS:
        raise SubtitleReadbackError(
            f"D{clip_index} 高光位于正文前5秒，应选择“{NO_HIGHLIGHT_MARKER}”或另选后文")
    return {
        "mode": "highlight",
        "highlightContent": content,
        "hook": {
            "startUtteranceIndex": indexes[0],
            "endUtteranceIndex": indexes[-1],
            "sourceStartMs": int(matched[0]["startMs"]),
            "sourceEndMs": int(matched[-1]["endMs"]),
            "reason": "飞书终稿回读确认的高光片段",
        },
    }


def compile_approved_plan(batch_id: str, rows: list[dict], base_plan: list[dict],
                          utterances: list[dict], *, require_record_id: bool = True,
                          allow_pending: bool = False,
                          speech_activity: dict | None = None,
                          authoritative_retime: bool = False,
                          publish_lexicon=None,
                          whole_source_duration_ms: int | None = None,
                          display_only: bool = False,
                          ) -> tuple[list[dict], dict]:
    """纯函数：飞书终稿 + 原计划 + 原时间轴 → 批准计划和审计报告。"""
    if display_only and whole_source_duration_ms is None:
        raise SubtitleReadbackError("仅完整口播可以只修正显示文字")
    profile = profile_for_batch(batch_id)
    allowed_accounts = tuple(profile.get("accounts") or ACCOUNTS)
    bad_status = [r for r in rows if r.get("status") not in VALID_STATUSES]
    if bad_status:
        raise SubtitleReadbackError(
            "飞书存在非法状态：" + "、".join(str(r.get("status")) for r in bad_status[:3]))
    pending = [r for r in rows if r.get("status") in PENDING_STATUSES]
    if pending and not allow_pending:
        raise SubtitleReadbackError(f"飞书还有 {len(pending)} 条待选或仅剪辑通过，必须由老师选中、通过或弃选")
    selected_rows = [r for r in rows if is_selected_status(r.get("status"))]
    if not selected_rows:
        raise SubtitleReadbackError("飞书没有选中任何选题")
    if whole_source_duration_ms is not None and (
            type(whole_source_duration_ms) is not int
            or whole_source_duration_ms <= 0
            or len(base_plan) != 1
            or len(selected_rows) != 1
            or authoritative_retime):
        raise SubtitleReadbackError("完整口播需要已核验的原片时长和唯一整片选题")
    if publish_lexicon is not None:
        try:
            assert_human_text_clean(selected_rows, publish_lexicon)
        except PublishTextPolicyError as error:
            raise SubtitleReadbackError(str(error)) from None
    selected_indexes = [int(row.get("index", 0)) for row in selected_rows]
    if len(selected_indexes) != len(set(selected_indexes)):
        raise SubtitleReadbackError("飞书选中项存在重复序号，无法唯一对应选题")
    selected_record_ids = [str(row.get("recordId") or "") for row in selected_rows]
    nonempty_record_ids = [value for value in selected_record_ids if value]
    if len(nonempty_record_ids) != len(set(nonempty_record_ids)):
        raise SubtitleReadbackError("飞书选中项存在重复 recordId")

    plans_by_index = {int(item["index"]): item for item in base_plan}
    approved, reports = [], []
    for row in selected_rows:
        index = int(row.get("index", 0))
        base = plans_by_index.get(index)
        if not base:
            raise SubtitleReadbackError(f"飞书 D{index} 在 semantic-plan.json 中不存在")
        record_id = str(row.get("recordId") or "").strip()
        if require_record_id and not record_id:
            raise SubtitleReadbackError(f"D{index} 缺少飞书 recordId")
        feishu_title = str(row.get("title") or "").strip()
        account = [a for a in (row.get("account") or []) if a in allowed_accounts]
        if not account:
            raise SubtitleReadbackError(f"D{index} 未选择有效的适用账号")

        original_start = int(base["startUtteranceIndex"])
        original_end = int(base["endUtteranceIndex"])
        if whole_source_duration_ms is not None and (
                original_start != 0 or original_end != len(utterances) - 1
                or base.get("hook")):
            raise SubtitleReadbackError(f"D{index} 的完整口播计划须保留首句到末句和原开头")
        parsed = parse_approved_content(str(row.get("content") or ""), clip_index=index)
        retime_removals = []
        retime_audit = None
        if authoritative_retime:
            aligned, retime_removals, retime_audit = align_authoritative_content(
                parsed, utterances, start=original_start,
                end=original_end, clip_index=index,
                speech_activity=speech_activity)
        else:
            aligned = align_content(parsed, utterances, start=original_start,
                                    end=original_end, clip_index=index)
        kept = [item["utteranceIndex"] for item in aligned]
        first_kept, last_kept = kept[0], kept[-1]
        kept_set = set(kept)
        deleted = ([] if authoritative_retime else
                   [i for i in range(original_start, original_end + 1) if i not in kept_set])
        if whole_source_duration_ms is not None and deleted:
            raise SubtitleReadbackError(f"D{index} 的完整口播须保留全部字幕行")
        deleted_head = [i for i in deleted if i < first_kept]
        deleted_tail = [i for i in deleted if i > last_kept]
        deleted_middle = [i for i in deleted if first_kept < i < last_kept]
        middle_ranges = _ranges(deleted_middle)
        removed_ms = sum(
            int(utterances[range_end]["end_time"]) - int(utterances[range_start]["start_time"])
            for range_start, range_end in middle_ranges
        )
        expected_ms = (int(utterances[last_kept]["end_time"])
                       - int(utterances[first_kept]["start_time"]) - removed_ms)
        if expected_ms < MIN_APPROVED_DURATION_MS:
            raise SubtitleReadbackError(
                f"D{index} 人工删句后预计只剩 {expected_ms}ms，内容不足，拒绝录制")

        edits = []
        partial_removals = list(retime_removals)
        unmapped_partial_deletions = []
        approved_subtitles = []
        text_correction_indexes = []
        for item in aligned:
            if authoritative_retime:
                changed = True
                scoped_removals = [
                    removal for removal in retime_removals
                    if int(removal["endMs"]) > int(item["startMs"])
                    and int(removal["startMs"]) < int(item["endMs"])
                ]
                analysis = {"removals": scoped_removals, "hasTextCorrection": True}
            else:
                changed = item["approvedText"].strip() != item["text"].strip()
                if display_only:
                    analysis = {"removals": [], "hasTextCorrection": changed}
                else:
                    analysis = analyze_inline_edit(
                        utterances[item["utteranceIndex"]], item["approvedText"],
                        clip_index=index, utterance_index=item["utteranceIndex"],
                        display_lexicon=publish_lexicon)
                scoped_removals = [{
                    **removal,
                    "utteranceIndex": item["utteranceIndex"],
                    "reason": "飞书人工终稿删除句内文字，对应音视频同步删除",
                } for removal in analysis["removals"]]
                partial_removals.extend(scoped_removals)
            source_utterance_index = item["utteranceIndex"]
            scoped_unmapped = [{
                **unmapped,
                "utteranceIndex": source_utterance_index,
            } for unmapped in analysis.get("unmappedLegacyDeletions", [])]
            unmapped_partial_deletions.extend(scoped_unmapped)
            if analysis["hasTextCorrection"]:
                text_correction_indexes.append(item["utteranceIndex"])
            if changed:
                edits.append({
                    "utteranceIndex": item["utteranceIndex"],
                    "before": (item.get("sourceText") if authoritative_retime
                               else item["text"]),
                    "after": item["approvedText"],
                    "textCorrection": analysis["hasTextCorrection"],
                    "partialRemovals": scoped_removals,
                })
            approved_subtitles.append({
                "utteranceIndex": item["utteranceIndex"],
                "sourceStartMs": item["startMs"],
                "sourceEndMs": item["endMs"],
                "sourceSpans": _subtract_time_ranges(
                    item["startMs"], item["endMs"], scoped_removals),
                "timestamp": item["timestamp"],
                "text": item["approvedText"],
            })
        partial_removed_ms = sum(
            int(item["endMs"]) - int(item["startMs"]) for item in partial_removals)
        expected_ms -= partial_removed_ms
        if expected_ms < MIN_APPROVED_DURATION_MS:
            raise SubtitleReadbackError(
                f"D{index} 行内删句后预计只剩 {expected_ms}ms，内容不足，拒绝录制")
        removal_ranges = [{
            "startUtteranceIndex": range_start,
            "endUtteranceIndex": range_end,
            "startMs": int(utterances[range_start]["start_time"]),
            "endMs": int(utterances[range_end]["end_time"]),
            "reason": "飞书人工终稿删除字幕行，对应音视频同步删除",
        } for range_start, range_end in middle_ranges]

        validate_approved_subtitle_survival(
            clip_index=index,
            approved_subtitles=approved_subtitles,
            removal_ranges=[*partial_removals, *removal_ranges],
            speech_activity=speech_activity,
        )

        display_title = TITLE_PREFIX_RE.sub("", feishu_title).strip() or feishu_title
        if title_disabled(display_title):
            display_title = ""
        short_title = str(row.get("shortTitle", base.get("shortTitle", "")) or "").strip()
        video_description = str(
            row.get("videoDescription", base.get("videoDescription", "")) or ""
        ).strip()
        _validate_publish_metadata(index, display_title, short_title, video_description)
        highlight = _compile_highlight_choice(
            row, aligned, utterances, clip_index=index,
            body_start_index=first_kept, locked_hook=base.get("hook"), batch_id=batch_id)
        whole_source_range = None
        whole_source_partial_edit_authorization = None
        if whole_source_duration_ms is not None:
            if unmapped_partial_deletions or highlight["hook"]:
                raise SubtitleReadbackError(f"D{index} 的完整口播须保留所有字幕对应的原音画和原开头")
            if partial_removals:
                authorization = _whole_source_partial_edit_authorization(batch_id, record_id)
                actual_deleted_text = [str(item.get("sourceText") or "").strip()
                                       for item in partial_removals]
                if (not authorization or len(partial_removals) != 1
                        or actual_deleted_text != [authorization["sourceText"]]):
                    raise SubtitleReadbackError(
                        f"D{index} 完整口播含未获单独授权的行内删字，拒绝删除对应原音画")
                whole_source_partial_edit_authorization = authorization
            if (utterances[first_kept]["start_time"] < 0
                    or utterances[last_kept]["end_time"] > whole_source_duration_ms):
                raise SubtitleReadbackError(f"D{index} 的字幕时间超出完整口播原片边界")
            expected_ms = whole_source_duration_ms
            whole_source_range = {"startMs": 0, "endMs": expected_ms}
        approved.append({
            **base,
            **({"wholeSourceRange": whole_source_range} if whole_source_range else {}),
            "title": display_title,
            "titleLines": [] if title_disabled(display_title) else [display_title],
            "feishuTitle": feishu_title,
            "shortTitle": short_title,
            "videoDescription": video_description,
            "account": account,
            "reviewStatus": row["status"],
            "recordId": record_id,
            "startUtteranceIndex": first_kept,
            "endUtteranceIndex": last_kept,
            "strictHumanBoundaries": True,
            "hook": highlight["hook"],
            "highlightMode": highlight["mode"],
            "highlightContent": highlight["highlightContent"],
            "cleanup": {
                # 本层只编译人工删除。无语音停顿由独立 FSMN-VAD 产物在录制前注入，
                # 禁止继续用字幕/字词时间戳间隔猜测气口。
                "autoDetect": False,
                "maxPauseMs": 1000,
                "keepPauseMs": 0,
                "minRemovalMs": 20,
                "removeSourceRangesMs": [{
                    **item,
                } for item in partial_removals],
                "removeUtteranceRanges": [{
                    "startUtteranceIndex": item["startUtteranceIndex"],
                    "endUtteranceIndex": item["endUtteranceIndex"],
                    "reason": item["reason"],
                } for item in removal_ranges],
            },
            "approvedSubtitles": approved_subtitles,
            "approvalAudit": {
                "originalStartUtteranceIndex": original_start,
                "originalEndUtteranceIndex": original_end,
                "keptUtteranceIndexes": kept,
                "deletedHeadUtteranceIndexes": deleted_head,
                "deletedMiddleUtteranceIndexes": deleted_middle,
                "deletedTailUtteranceIndexes": deleted_tail,
                "editedUtteranceIndexes": [item["utteranceIndex"] for item in edits],
                "textCorrectionUtteranceIndexes": text_correction_indexes,
                "partialRemovalRanges": partial_removals,
                "unmappedLegacyDeletions": unmapped_partial_deletions,
                "wholeSourcePartialEditAuthorization": whole_source_partial_edit_authorization,
                "expectedDurationMs": expected_ms,
                "authoritativeRetime": retime_audit,
            },
        })
        reports.append({
            "index": index,
            "recordId": record_id,
            "feishuTitle": feishu_title,
            "account": account,
            "originalRange": [original_start, original_end],
            "approvedRange": [first_kept, last_kept],
            "keptCount": len(kept),
            "editedCount": len(edits),
            "textCorrectionCount": len(set(text_correction_indexes)),
            "edits": edits,
            "deletedCount": len(deleted),
            "partialDeletionCount": len(partial_removals),
            "partialRemovalRanges": partial_removals,
            "deletedHead": deleted_head,
            "deletedMiddle": deleted_middle,
            "deletedTail": deleted_tail,
            "removalRanges": removal_ranges,
            "expectedDurationMs": expected_ms,
            "highlightMode": highlight["mode"],
            "authoritativeRetime": retime_audit,
        })

    approved.sort(key=lambda item: int(item["index"]))
    reports.sort(key=lambda item: int(item["index"]))
    summary = {
        "selected": len(approved),
        "pendingExcluded": len(pending) if allow_pending else 0,
        "editedUtterances": sum(item["editedCount"] for item in reports),
        "textCorrectionUtterances": sum(item["textCorrectionCount"] for item in reports),
        "deletedUtterances": sum(item["deletedCount"] for item in reports),
        "partialDeletionRanges": sum(item["partialDeletionCount"] for item in reports),
        "boundaryDeletionClips": sum(bool(item["deletedHead"] or item["deletedTail"])
                                     for item in reports),
        "middleDeletionClips": sum(bool(item["deletedMiddle"]) for item in reports),
        "highlightClips": sum(item["highlightMode"] == "highlight" for item in reports),
        "bodyOpeningClips": sum(item["highlightMode"] == "body_opening" for item in reports),
    }
    return approved, {"batchId": batch_id, "summary": summary, "items": reports}


def pin_retest_rows(rows: list[dict], manifest: dict) -> list[dict]:
    """Pin tasks and legacy frozen batches; later selections cannot leak in."""
    orchestration = manifest.get("orchestration") or {}
    retest = orchestration.get("retest") or {}
    pinned_record_ids = {
        str(value) for value in retest.get("recordIds") or []
        if str(value).strip()
    } if retest.get("active") else set(orchestration.get("selectedRecordIds") or [])
    if not pinned_record_ids:
        # Old manifests may predate record-ID freezing. Keep their original
        # index scope, rejecting ambiguity rather than admitting new selections.
        indexes = set(orchestration.get("selectedIndexes") or [])
        if not indexes:
            return rows
        filtered = [row for row in rows if int(row.get("index") or 0) in indexes]
        if ({int(row["index"]) for row in filtered} != indexes
                or len(filtered) != len(indexes)
                or any(not is_selected_status(row.get("status")) for row in filtered)):
            raise SubtitleReadbackError("冻结的制作记录缺失、重复或已取消选中，拒绝扩大生产集合")
        return filtered
    filtered = [
        row for row in rows
        if str(row.get("recordId") or "") in pinned_record_ids
    ]
    found = {str(row.get("recordId") or "") for row in filtered}
    if found != pinned_record_ids or len(filtered) != len(pinned_record_ids):
        raise SubtitleReadbackError(
            "单条重测的飞书 record-id 缺失或重复，拒绝扩大到其他记录")
    if any(not is_selected_status(row.get("status")) for row in filtered):
        raise SubtitleReadbackError("锁定的制作记录不再全部选中，不能缩减或扩大制作范围")
    return filtered


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="飞书人工字幕终稿回读与批准计划编译")
    parser.add_argument("--job", required=True, help="batch-id")
    parser.add_argument("--dry-run", action="store_true", help="只校验，不写产物、不推进阶段")
    parser.add_argument("--local-snapshot", action="store_true",
                        help="开发/测试：使用本地 feishu-rows.json，不访问飞书")
    parser.add_argument("--selected-only", action="store_true",
                        help="用户明确只处理当前选中项时，把其余待选项排除在本轮批准计划外")
    args = parser.parse_args()
    from .production_events import progress
    with progress(args.job, "subtitle_readback", not args.dry_run and not args.local_snapshot) as event:
        return _readback(args, event)


def _readback(args, event):
    manifest = read_manifest(args.job)
    if manifest.get("orchestration", {}).get("feiyiMonthly"):
        raise SubtitleReadbackError("菲一月运请通过当前草稿合审回读人工稿")
    if manifest.get("singleRender") or manifest.get("renderTask"):
        from .render_tasks import verify
        verify(args.job)
    if manifest.get("stage") != "awaiting_selection":
        raise SubtitleReadbackError(
            f"批次 {args.job} 当前 stage={manifest.get('stage')}，必须是 awaiting_selection")
    directory = job_dir(args.job)
    base_plan = read_json(directory / "semantic-plan.json")
    source = read_json(directory / "semantic-source.json")
    utterances = source["result"]["utterances"]
    from .speech_activity import ARTIFACT_NAME, artifact_is_current
    if not artifact_is_current(args.job, manifest):
        raise SubtitleReadbackError(
            "缺少当前素材对应的无语音检测产物；请先运行 "
            f"python -m pipeline.speech_activity --job {args.job}")
    speech_activity = read_json(directory / ARTIFACT_NAME)
    if args.local_snapshot:
        rows = pin_retest_rows(
            (read_json(directory / "feishu-rows.json") or {}).get("rows", []), manifest)
        before_fp = readback_fingerprint(rows)
    else:
        from .feishu_sync import _pull_feishu, fetch_remote_rows
        retest = (manifest.get("orchestration") or {}).get("retest") or {}
        remote_batch = str(retest.get("sourceBatchId") or args.job)
        if manifest.get("renderTask"):
            from .render_tasks import fetch_rows
            remote_rows = fetch_rows(manifest["renderTask"])
        elif remote_batch == args.job:
            remote_rows = _pull_feishu(args.job)
        else:
            # A fresh-transcription retest reuses exactly one existing record;
            # it does not clone that row into the new batch.
            remote_rows = fetch_remote_rows(remote_batch)
        rows = pin_retest_rows(remote_rows, manifest)
        before_fp = readback_fingerprint(rows)

    active_retest_path = directory / "active-retest.json"
    active_retest = read_json(active_retest_path) if active_retest_path.exists() else {}
    publish_lexicon = load_publish_lexicon()
    if event:
        from .production_events import issue_details
        from .publish_text_policy import scan_publish_fields, FEISHU_FIELDS
        event["issues"] = issue_details(scan_publish_fields(rows, FEISHU_FIELDS, publish_lexicon))
    whole_source_duration_ms = None
    if (manifest.get("isolatedTopics") or {}).get("wholeSource") is True:
        whole_source_duration_ms = (source["result"].get("sourceProvenance") or {}).get(
            "mediaDurationMs", 0)
    approved, report = compile_approved_plan(
        args.job, rows, base_plan, utterances, require_record_id=True,
        allow_pending=args.selected_only, speech_activity=speech_activity,
        authoritative_retime=(active_retest.get("timelineMapping")
                              == "targeted-explicit-utterance-range"),
        publish_lexicon=publish_lexicon,
        whole_source_duration_ms=whole_source_duration_ms)

    # 正式远程路径在落盘前再读一次，防止编译期间人工稿发生变化。
    if not args.local_snapshot:
        if manifest.get("renderTask"):
            remote_rows_after = fetch_rows(manifest["renderTask"])
        elif remote_batch == args.job:
            remote_rows_after = _pull_feishu(args.job)
        else:
            remote_rows_after = fetch_remote_rows(remote_batch)
        rows_after = pin_retest_rows(remote_rows_after, manifest)
        after_fp = readback_fingerprint(rows_after)
        if after_fp != before_fp:
            raise SubtitleReadbackError("飞书人工稿在回读编译期间发生变化，请重新运行")
    if manifest.get("singleRender") or manifest.get("renderTask"):
        from .render_tasks import verify
        verify(args.job)

    plan_fp = _fingerprint(approved)
    highlight_selection = {
        "version": 1,
        "batchId": args.job,
        "approvedPlanFingerprint": plan_fp,
        "readbackFingerprint": before_fp,
        "items": [{
            "index": int(item["index"]),
            "recordId": str(item.get("recordId") or ""),
            "mode": item["highlightMode"],
            "highlightContent": item["highlightContent"],
            "hook": item.get("hook"),
            "reason": "飞书字幕终稿回读",
        } for item in approved],
    }
    report.update({
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "readbackFingerprint": before_fp,
        "approvedPlanFingerprint": plan_fp,
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
    })
    print("[字幕回读] " + " / ".join([
        f"选中 {report['summary']['selected']}",
        f"本轮排除待选 {report['summary']['pendingExcluded']}",
        f"字幕改字 {report['summary']['textCorrectionUtterances']} 句",
        f"行内删除 {report['summary']['partialDeletionRanges']} 段",
        f"整行删除 {report['summary']['deletedUtterances']} 句",
        f"头尾删句片段 {report['summary']['boundaryDeletionClips']}",
        f"中间删句片段 {report['summary']['middleDeletionClips']}",
    ]))
    if args.dry_run:
        print("[dry-run] 校验通过；未写文件、未推进 stage")
        return 0

    snapshot = {
        "batchId": args.job,
        "capturedAt": report["generatedAt"],
        "fingerprint": before_fp,
        "rows": _snapshot_rows(rows),
    }
    write_json(directory / "feishu-approved-snapshot.json", snapshot)
    write_json(directory / "subtitle-readback-report.json", report)
    write_json(directory / "subtitle-approved-plan.json", approved)
    write_json(directory / HIGHLIGHT_SELECTION_JSON, highlight_selection)
    record_job_policy_report(
        args.job, publish_lexicon, stage="human_subtitle_readback", changes=[])
    advance_stage(args.job, "subtitle_approved", artifacts={
        "feishuApprovedSnapshot": "feishu-approved-snapshot.json",
        "subtitleReadbackReport": "subtitle-readback-report.json",
        "subtitleApprovedPlan": "subtitle-approved-plan.json",
        "subtitleApprovedPlanFingerprint": plan_fp,
        "highlightSelection": HIGHLIGHT_SELECTION_JSON,
        "highlightSelectionFingerprint": _fingerprint(highlight_selection),
        "selected": len(approved),
    })
    print(f"[完成] {len(approved)} 条人工终稿已批准 → subtitle-approved-plan.json")
    return 0


def cli() -> int:
    try:
        return main()
    except SubtitleReadbackError as error:
        print(f"❌ {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(cli())
