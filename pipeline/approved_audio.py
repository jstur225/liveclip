#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Reconcile automatic no-speech candidates with verified VAD speech.

An approved subtitle proves that some text should remain, but its ASR-derived
``sourceSpans`` are not a reliable description of continuous speech. In
particular, old timelines can stretch a short phrase across a long visual
pause. Automatic cleanup therefore protects only VAD speech islands (plus a
small consonant-edge guard), never the whole subtitle span.
"""
from __future__ import annotations


VERIFIED_SPEECH_GUARD_MS = 150
MIN_NO_SPEECH_MS = 1000
VERIFIED_SPEECH_REASON = "VAD已确认真实人声，只保护发声小岛"


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start_ms, end_ms in sorted(ranges):
        if end_ms <= start_ms:
            continue
        previous = merged[-1] if merged else None
        if previous and start_ms <= previous[1]:
            merged[-1] = (previous[0], max(previous[1], end_ms))
        else:
            merged.append((start_ms, end_ms))
    return merged


def _subtract_ranges(start_ms: int, end_ms: int,
                     protected: list[tuple[int, int]]) -> list[tuple[int, int]]:
    fragments = [(start_ms, end_ms)]
    for protected_start, protected_end in protected:
        result = []
        for fragment_start, fragment_end in fragments:
            overlap_start = max(fragment_start, protected_start)
            overlap_end = min(fragment_end, protected_end)
            if overlap_end <= overlap_start:
                result.append((fragment_start, fragment_end))
                continue
            if fragment_start < overlap_start:
                result.append((fragment_start, overlap_start))
            if overlap_end < fragment_end:
                result.append((overlap_end, fragment_end))
        fragments = result
    return fragments


def verified_speech_islands(speech_segments: list[dict], *, body_start: int,
                            body_end: int,
                            guard_ms: int = VERIFIED_SPEECH_GUARD_MS) -> list[dict]:
    """Return merged VAD speech ranges with a bounded consonant-edge guard."""
    guard_ms = max(0, int(guard_ms))
    return [
        {"startMs": start_ms, "endMs": end_ms}
        for start_ms, end_ms in _merge_ranges([
            (
                max(int(body_start), int(segment["startMs"]) - guard_ms),
                min(int(body_end), int(segment["endMs"]) + guard_ms),
            )
            for segment in speech_segments or []
            if int(segment["endMs"]) > int(body_start)
            and int(segment["startMs"]) < int(body_end)
        ])
    ]


def resolve_verified_speech_no_speech_ranges(
        no_speech_ranges: list[dict], approved_subtitles: list[dict],
        speech_segments: list[dict], *,
        guard_ms: int = VERIFIED_SPEECH_GUARD_MS,
        min_no_speech_ms: int = MIN_NO_SPEECH_MS,
) -> tuple[list[dict], list[dict]]:
    """Return effective deletions and a duration-conserving conflict audit.

    ``no_speech_ranges`` are deletion candidates, not unquestionable truth:
    waveform boundary refinement can overlap the ends of adjacent VAD speech
    segments. Those verified speech islands receive a small edge guard. The
    remaining fragments are deleted only when each is still strictly longer
    than the business threshold.

    Approved subtitle spans are used only to establish the clip body. They do
    not protect audio by themselves, because an ASR timestamp may include a
    genuine action pause.
    """
    if not approved_subtitles:
        return [], []
    body_start = min(int(row["sourceStartMs"]) for row in approved_subtitles)
    body_end = max(int(row["sourceEndMs"]) for row in approved_subtitles)
    verified = [
        (int(item["startMs"]), int(item["endMs"]))
        for item in verified_speech_islands(
            speech_segments, body_start=body_start, body_end=body_end,
            guard_ms=guard_ms)
    ]

    effective: list[dict] = []
    audit: list[dict] = []
    for raw in no_speech_ranges or []:
        start_ms = max(body_start, int(raw["startMs"]))
        end_ms = min(body_end, int(raw["endMs"]))
        if end_ms <= start_ms:
            continue
        protected = _merge_ranges([
            (max(start_ms, speech_start), min(end_ms, speech_end))
            for speech_start, speech_end in verified
            if speech_end > start_ms and speech_start < end_ms
        ])
        fragments = _subtract_ranges(start_ms, end_ms, protected)
        kept_fragments = [
            (fragment_start, fragment_end)
            for fragment_start, fragment_end in fragments
            if fragment_end - fragment_start > min_no_speech_ms
        ]
        discarded_fragments = [
            (fragment_start, fragment_end)
            for fragment_start, fragment_end in fragments
            if fragment_end - fragment_start <= min_no_speech_ms
        ]
        reason = str(
            raw.get("reason")
            or "FSMN-VAD 检出超过1秒的无语音停顿，整段删除"
        )
        for fragment_start, fragment_end in kept_fragments:
            effective.append({
                "startMs": fragment_start,
                "endMs": fragment_end,
                "reason": reason,
            })

        candidate_ms = end_ms - start_ms
        protected_ms = sum(end - start for start, end in protected)
        applied_ms = sum(end - start for start, end in kept_fragments)
        discarded_ms = sum(end - start for start, end in discarded_fragments)
        unexplained_ms = candidate_ms - protected_ms - applied_ms - discarded_ms
        audit.append({
            "reason": VERIFIED_SPEECH_REASON,
            "originalRange": {
                "startMs": int(raw["startMs"]),
                "endMs": int(raw["endMs"]),
            },
            "clippedRange": {"startMs": start_ms, "endMs": end_ms},
            "verifiedSpeechIslands": [
                {"startMs": start, "endMs": end}
                for start, end in protected
            ],
            "resultingDeletionRanges": [
                {"startMs": start, "endMs": end}
                for start, end in kept_fragments
            ],
            "discardedShortResiduals": [
                {"startMs": start, "endMs": end}
                for start, end in discarded_fragments
            ],
            "accounting": {
                "candidateMs": candidate_ms,
                "appliedDeletionMs": applied_ms,
                "verifiedSpeechProtectedMs": protected_ms,
                "discardedShortResidualMs": discarded_ms,
                "unexplainedMs": unexplained_ms,
            },
        })
    return effective, audit
