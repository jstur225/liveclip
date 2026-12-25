"""Conservative, source-time pause compression for approved ordinary clips."""
from itertools import pairwise

import numpy as np

from . import cut_audio as ca
from .approved_audio import VERIFIED_SPEECH_GUARD_MS

DETECTOR = "short-pause"
FRAME_MS = 10
QUIET_DB = -35
BRIDGE_DB = -30
MIN_MS, MAX_MS = 300, 1000
SEPARATION_MS = 150


def quiet_gaps(wave, offset):
    """Peak gate on 16 kHz mono PCM. Never concatenate scattered weak noises."""
    size = 16 * FRAME_MS
    blocks = wave[:len(wave) // size * size].reshape(-1, size)
    peaks = np.abs(blocks).max(axis=1)
    low = peaks <= 10 ** (QUIET_DB / 20)
    edges = np.flatnonzero(np.diff(np.r_[False, low, False])).tolist()
    runs = []
    for i, j in zip(edges[::2], edges[1::2]):
        if j - i < 8:
            continue
        if runs:
            start, end, noise = runs[-1]
            if (i - end + noise < 6 and
                    np.all(peaks[end:i] <= 10 ** (BRIDGE_DB / 20))):
                runs[-1] = (start, j, noise + i - end)
                continue
        runs.append((i, j, 0))
    for i, j, noise in runs:
        if MIN_MS <= (j - i) * FRAME_MS <= MAX_MS:
            yield offset + i * FRAME_MS, offset + j * FRAME_MS, noise * FRAME_MS


def _anchors(words, a, b):
    """Require a real gap between adjacent recognized sounds around the centre."""
    mid = (a + b) // 2
    for (left, _, end), (right, start, _) in pairwise(words):
        if a - 250 <= end < mid < start <= b + 250:
            return left, right, end, start
    return None


def _target(rows, mid, duration, anchors):
    # Subtitle text selects pacing only. Its timestamps never authorize a cut.
    left = next((r for r in reversed(rows) if r["sourceStartMs"] <= mid), None)
    right = next((r for r in rows if r["sourceStartMs"] > mid), None)
    boundary = left and right and max(mid - left["sourceEndMs"], right["sourceStartMs"] - mid) <= 650
    if not boundary or left["sourceEndMs"] > mid + 180:
        kind = "phrase"
    else:
        kind, _ = ca.pause_target(left["text"], ca._normal(right["text"]))
    targets = ({"phrase": 100, "sentence": 130, "turn": 160, "emphasis": 180}
               if duration < 600 else
               {"phrase": 120, "sentence": 150, "turn": 180, "emphasis": 200})
    # A stretched subtitle can straddle the pause. Matching its last and
    # next first sounds raises the combined minimum even for asymmetric gaps.
    side = targets[kind] // 2
    if kind == "phrase":
        for before, after in pairwise(rows):
            if (abs(before["sourceEndMs"] - mid) <= 1000
                    and abs(after["sourceStartMs"] - mid) <= 1000
                    and ca._normal(before["text"]).endswith(anchors[0])
                    and ca._normal(after["text"]).startswith(anchors[1])):
                kind, _ = ca.pause_target(before["text"], ca._normal(after["text"]))
                break
    return kind, targets[kind], side


def _protected(item, body, a, b, cuts):
    if a < body[0] + SEPARATION_MS or b > body[1] - SEPARATION_MS:
        return "body-edge"
    hook = item.get("hook")
    if hook and hook["sourceStartMs"] < b and hook["sourceEndMs"] > a:
        return "hook"
    if any(c["startMs"] < b + SEPARATION_MS and c["endMs"] > a - SEPARATION_MS for c in cuts):
        return "near-edit"
    if any(x < b and y > a for x, y in item["cleanup"].get("briefSpeechSegments", [])):
        return "brief-speech"
    # Long VAD segments often include pauses. Check for a distinct speech
    # island inside the gap, accounting for padding in the merged VAD record.
    for island in item["cleanup"].get("protectedSpeechIslands", []):
        if (a <= island["startMs"] + VERIFIED_SPEECH_GUARD_MS
                and island["endMs"] - VERIFIED_SPEECH_GUARD_MS <= b):
            return "speech-island"
    for row in item["approvedSubtitles"]:
        spans = row.get("sourceSpans") or [
            {"startMs": row["sourceStartMs"], "endMs": row["sourceEndMs"]}]
        if any(a <= s["startMs"] and s["endMs"] <= b for s in spans):
            return "subtitle"
    return None


def propose(item, body, wave, offset, get_window):
    cleanup = item["cleanup"]
    cuts = list(cleanup["removeSourceRangesMs"])
    audit = {"minMs": MIN_MS, "maxMs": MAX_MS, "peakDb": QUIET_DB,
             "bridgeDb": BRIDGE_DB, "events": []}
    cleanup["shortPauseAudit"] = audit
    for a, b, noise in quiet_gaps(wave, offset):
        if b <= body[0] or a >= body[1]:
            continue
        event = {"gapMs": [a, b], "bridgedMs": noise}
        audit["events"].append(event)
        reason = _protected(item, body, a, b, cuts)
        if reason:
            event["decision"] = reason
            continue
        mid = (a + b) // 2
        starts = [max(0, mid - n) for n in (3000, 5000)]
        if starts[0] - starts[1] < 1000:
            event["decision"] = "insufficient-context"
            continue
        evidence = [_anchors(get_window(t)[1], a, b) for t in starts]
        event["anchors"] = evidence
        first, second = evidence
        if (not first or not second or first[:2] != second[:2]
                or any(abs(first[i] - second[i]) > 120 for i in (2, 3))):
            event["decision"] = "uncertain-speech"
            continue
        kind, target, side = _target(item["approvedSubtitles"], mid, b - a, first)
        start = max(a + side, first[2] + 25, second[2] + 25)
        end = min(b - side, first[3] - 25, second[3] - 25)
        if start - a + b - end < target:
            start = max(start, a + target // 2)
            end = min(end, b - target // 2)
        if end - start < max(100, cleanup.get("minRemovalMs", 20)):
            event["decision"] = "too-little-gain"
            continue
        event.update(decision="cut", cutMs=[start, end], pauseType=kind,
                     targetPauseMs=target, keptMs=b - a - (end - start))
        cuts.append({"startMs": start, "endMs": end, "detector": DETECTOR,
                     "reason": "原声双阈值与两次 Paraformer 对齐确认短停顿"})
    cleanup["removeSourceRangesMs"] = sorted(cuts, key=lambda c: c["startMs"])
    summarize(cleanup)


def summarize(cleanup):
    audit = cleanup["shortPauseAudit"]
    kept = [c for c in cleanup["removeSourceRangesMs"] if c.get("detector") == DETECTOR]
    audit.update(count=len(kept), removedMs=sum(c["endMs"] - c["startMs"] for c in kept))


def restore(cleanup, bounds, reason):
    for event in cleanup["shortPauseAudit"]["events"]:
        if event.get("cutMs") == list(bounds):
            event["decision"] = reason
    cleanup["removeSourceRangesMs"] = [
        c for c in cleanup["removeSourceRangesMs"]
        if c.get("detector") != DETECTOR or (c["startMs"], c["endMs"]) != bounds]
    summarize(cleanup)
