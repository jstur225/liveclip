"""Audition the approved cut on real PCM before encoding any video.

All proposals are bounded edits to the *render copy*. No voice synthesis,
word replacement, speed changes or fallback to an unapproved transcript.
"""
import re
from functools import lru_cache
from itertools import pairwise

import numpy as np

from . import cut_audio as ca
from . import short_pauses

MAX_EDGE_MS = 340
FADE_MS = 6


@lru_cache(maxsize=4096)
def _phone(c):
    from pypinyin import Style, lazy_pinyin

    if c == "+":
        c = "加"
    return lazy_pinyin(c, style=Style.TONE3, neutral_tone_with_five=True)[0]


def phones(text):
    return tuple(_phone(c) for c in text)


def _spoken_number(text):
    # "300万" in a display transcript is read as 三百万. Restrict this
    # alternative to quantities so account numbers retain each digit.
    for zeros, unit in (("零零零", "千"), ("零零", "百")):
        text = re.sub(r"([一二三四五六七八九])" + zeros + r"(?=[万亿元人个块天岁次])",
                      lambda m, unit=unit: m[1] + unit, text)
    return text


def _distance(target, heard):
    """Minimum edit distance to an infix. Ignore unrelated words at both ends."""
    scores = [0] * (len(heard) + 1)
    for i, token in enumerate(target, 1):
        prev, scores = scores, [i]
        for j, other in enumerate(heard, 1):
            scores.append(min(prev[j] + 1, scores[j - 1] + 1, prev[j - 1] + (token != other)))
    return min(scores)


def _ranges(start, end, cuts):
    cursor = start
    spans = []
    for cut in cuts:
        if cut["endMs"] <= cursor or cut["startMs"] >= end:
            continue
        if cursor < cut["startMs"]:
            spans.append((cursor, cut["startMs"]))
        cursor = max(cursor, cut["endMs"])
    if cursor < end:
        spans.append((cursor, end))
    return spans


def _audio(wave, offset, spans, fade=FADE_MS):
    """Match the renderer's sample trims and per-side linear ramps."""
    chunks, seams = [], {}
    duration = 0
    for i, (a, b) in enumerate(spans):
        part = wave[(a - offset) * 16:(b - offset) * 16].copy()
        if len(part) != (b - a) * 16 or not len(part):
            raise ca.CutAudioError(f"原音区间不完整 {a}–{b}ms")
        n = min(fade * 16, len(part) // 2)
        if n:
            ramp = np.arange(n, dtype=np.float32) / n
            part[:n] *= ramp
            part[-n:] *= 1 - ramp
        if i:
            seams[duration] = (spans[i - 1][1], a)
        chunks.append(part)
        duration += b - a
    if not chunks:
        raise ca.CutAudioError("没有可用的原音片段")
    return np.concatenate(chunks), seams


def _outer(wave, offset, rows, index, guess, end):
    """Only reclaim an incomplete approved word with two independent alignments."""
    left, right = ca._context(rows, {"startUtteranceIndex": index, "endUtteranceIndex": index,
                                     "startMs": guess, "endMs": guess}, end)
    edges = []
    for before, after in ((2850, 3000), (3680, 2400)):
        t = max(offset, guess - before)
        local = wave[(t - offset) * 16:(guess + after - offset) * 16]
        words = ca.recognize(local, t)
        try:
            prev, nxt, support, hits = ca._match(left, right, words, guess, not end)
        except ca.CutAudioError:
            return guess
        if prev is None or nxt is None or support < 5 or hits < 4:
            return guess
        boundary = next((i for i, (l, r) in enumerate(pairwise(words), 1)
                         if l[2] == prev and r[1] == nxt), None)
        if not boundary:
            return guess
        if end:
            actual = "".join(w[0] for w in words[max(0, boundary - 2):boundary])
            wanted = ca._normal(left)[-2:]
            mark = min(nxt, prev + 24)
        else:
            actual = "".join(w[0] for w in words[boundary:boundary + 2])
            wanted = ca._normal(right)[:2]
            mark = max(prev, nxt - 24)
        if phones(actual) != phones(wanted):
            return guess
        edges.append(mark)
    if abs(edges[0] - edges[1]) > 90:
        return guess
    edge = min(edges) if end else max(edges)
    if not 40 <= (edge - guess) * (1 if end else -1) <= MAX_EDGE_MS:
        return guess
    # Stay on the selected side of the next syllable even when there is no gap.
    choices = range(edge - 30, edge + 1) if end else range(edge, edge + 31)
    return min(choices, key=lambda t: ca._rms(wave, offset, t - 4, t + 4) + abs(t - edge) * 0.00015)


def _bounds(item, rows, wave, offset, first, last, cuts):
    changed = []
    body = [first, last]
    for end in (False, True):
        pos = int(end)
        index = item["endUtteranceIndex" if end else "startUtteranceIndex"]
        edge = body[pos]
        if any(c["startMs"] <= edge <= c["endMs"] for c in cuts):
            continue
        if index == (len(rows) - 1 if end else 0):
            continue
        new = _outer(wave, offset, rows, index, edge, end)
        if new != edge:
            body[pos] = new
            changed.append({"part": "body", "edge": "end" if end else "start",
                            "wasMs": edge, "nowMs": new})
    hook = item.get("hook")
    if hook:
        lo, hi = hook["startUtteranceIndex"], hook["endUtteranceIndex"]
        original = [rows[lo]["start_time"], rows[hi]["end_time"]]
        bounds = [hook.get("sourceStartMs", original[0]), hook.get("sourceEndMs", original[1])]
        for pos, index in enumerate((lo, hi)):
            edge = bounds[pos]
            if edge != original[pos] or any(c["startMs"] <= edge <= c["endMs"] for c in cuts):
                continue
            new = _outer(wave, offset, rows, index, edge, bool(pos))
            if (new != edge and body[0] <= new <= body[1]
                    and abs(new - bounds[1 - pos]) <= 5000):
                bounds[pos] = new
                changed.append({"part": "hook", "edge": "end" if pos else "start",
                                "wasMs": edge, "nowMs": new})
        hook.update(sourceStartMs=bounds[0], sourceEndMs=bounds[1])
    return body, changed


def _snippet(wave, t, left, right):
    a = max(0, t - left)
    words = ca.recognize(wave[a * 16:(t + right) * 16], a)
    return "".join(c for c, i, j in words if j >= t - 1900 and i <= t + 1900)


def _fit(wave, t, target, window):
    heard = _snippet(wave, t, *window)
    return min(_distance(phones(label), phones(heard))
               for label in (target, _spoken_number(target))), heard


WINDOWS = ((2050, 2450), (3180, 3050))


def _evidence(wave, t, target):
    return [_fit(wave, t, target, w) for w in WINDOWS]


def _trial_target(issue):
    # Limit the context to speech close enough to the join to be heard in both windows.
    context = issue["context"]
    center = issue.get("contextOffset", len(context) // 2)
    return context[max(0, center - 4):center + max(1, len(issue["expected"])) + 4]


def _equivalent(issue):
    wanted, heard = issue["expected"], issue["heard"]
    if not wanted or not heard:
        return False
    if phones(wanted) == phones(heard):
        return True
    # Display aliases such as 命yun are intentional in approved captions.
    return bool(re.fullmatch("[a-z]{2,6}", wanted) and len(heard) == 1
                and _phone(heard).rstrip("12345") == wanted)


def _score(evidence):
    return sum(d for d, _ in evidence)


def _classify(issue, wave, t):
    if _equivalent(issue):
        return "same-sound", []
    target = _trial_target(issue)
    if len(target) < 3:
        return "uncertain", []
    evidence = _evidence(wave, t, target)
    if all(cost == 0 for cost, _ in evidence):
        return "context-confirmed", evidence
    if any(cost == 0 for cost, _ in evidence):
        return "inconsistent", evidence
    return "persistent", evidence



def _repeat_splits(words, target, count):
    """Exact phonetic subsequence with two omissions, one a repeated phrase."""
    src = phones("".join(w[0] for w in words))
    dst = phones(target)
    if not 2 <= count <= 10 or not 8 <= len(dst) <= 32:
        return
    for start in range(len(src) - len(dst) - count + 1):
        stop = start + len(dst) + count
        if src[start:start + 3] != dst[:3] or src[stop - 2:stop] != dst[-2:]:
            continue
        for n in range(1, count):
            for a in range(start + 3, stop - count - 2):
                b = a + n
                for c in range(b + 1, stop - (count - n) - 1):
                    d = c + count - n
                    size = d - c
                    if size < 2 or src[c:d] != src[d:d + size]:
                        continue
                    if src[start:a] + src[b:c] + src[d:stop] == dst:
                        yield a, b, c, d


def _repeat_candidate(wave, offset, cut, rows, cuts):
    """Recover a correct take only inside a manually edited line with a repeated phrase."""
    index = cut.get("utteranceIndex")
    row = next((r for r in rows if r["utteranceIndex"] == index), None)
    if row is None or "sourceCharRange" not in cut:
        return None
    start, stop = row["sourceStartMs"], row["sourceEndMs"]
    if stop - start > 8000 or any(c is not cut and start < c["startMs"] < stop
                                and start < c["endMs"] < stop for c in cuts):
        return None
    target = ca._normal(row["text"])
    count = len(ca._normal(cut.get("sourceText", "")))
    if count < 3:
        return None
    offsets = []
    for lead in (1550, 2480):
        t = max(offset, start - lead)
        original = wave[(t - offset) * 16:(stop + 1150 - offset) * 16]
        words = ca.recognize(original, t)
        choices = []
        for indices in _repeat_splits(words, target, count):
            points = []
            for k, j in enumerate(indices):
                prev, nxt = words[j - 1][2], words[j][1]
                if nxt < prev:
                    break
                points.append(ca._edge(wave, offset, (prev, nxt, 0, 0), bool(k % 2), 32)[0])
            if len(points) != 4:
                continue
            a, b, c, d = points
            if (abs(a - cut["startMs"]) <= 120 and 60 <= b - a and c - b >= 120
                    and 80 <= d - c and start < a and d < stop
                    and abs(d - cut["endMs"]) < 950):
                choices.append(points)
        if len(choices) != 1:
            return None
        offsets.append(choices[0])
    if max(abs(a - b) for a, b in zip(*offsets)) > 85:
        return None
    a, b, c, d = offsets[0]
    return [(a, b), (c, d)]


def _variants(cut, lower, upper, wave, offset, retry):
    """Bounded onset/release search. Do not cross a neighbouring keep or VAD guard."""
    a, b = cut["startMs"], cut["endMs"]
    if ca._vad(cut):
        return
    limit = 78 if retry else 54
    for sign in (-1, 1):
        for side in (1, 0):
            anchor = b if side else a
            for near, far in ((16, 33), (34, limit)):
                choices = [anchor + sign * j for j in range(near, far + 1)]
                pos = min(choices, key=lambda x: ca._rms(wave, offset, x - 4, x + 4)
                          + abs(x - anchor) * 0.0003)
                new_a, new_b = (a, pos) if side else (pos, b)
                if ((new_a == a or lower + 65 <= new_a)
                        and (new_b == b or new_b <= upper - 65) and new_b - new_a >= 45
                        and min(b, new_b) - max(a, new_a) >= (b - a) * 0.52):
                    yield [(new_a, new_b)]


def _replace(cuts, old, intervals):
    result = []
    for cut in cuts:
        if cut is not old:
            result.append(cut)
            continue
        for a, b in intervals:
            result.append(dict(cut, startMs=a, endMs=b, autoRepaired=True))
    return result


def _apply(item, cut, intervals, cuts):
    rows = item["approvedSubtitles"]
    if len(intervals) == 1:
        ca._retime_rows(rows, [(cut, dict(cut, startMs=intervals[0][0], endMs=intervals[0][1]))])
    else:
        row = next(r for r in rows if r["utteranceIndex"] == cut["utteranceIndex"])
        row["sourceSpans"] = [{"startMs": a, "endMs": b}
                              for a, b in _ranges(row["sourceStartMs"], row["sourceEndMs"], cuts)]
    for row in rows:
        for span in row.get("sourceSpans") or []:
            if not _ranges(span["startMs"], span["endMs"], cuts):
                raise ca.CutAudioError(f"自动修复覆盖了 U{row['utteranceIndex']} 的保留片段")


def _audition(item, body, wave, offset, cut, issue, baseline, retry):
    cleanup = item["cleanup"]
    cuts = cleanup["removeSourceRangesMs"]
    k = cuts.index(cut)
    left = cuts[k - 1]["endMs"] if k else body[0]
    right = cuts[k + 1]["startMs"] if k + 1 < len(cuts) else body[1]
    variants = list(_variants(cut, left, right, wave, offset, retry))
    split = _repeat_candidate(wave, offset, cut, item["approvedSubtitles"], cuts)
    if split:
        variants.insert(0, split)
    target = _trial_target(issue)
    best = None
    tried = 0
    for intervals in variants:
        new_cuts = _replace(cuts, cut, intervals)
        spans = _ranges(*body, new_cuts)
        pivot = intervals[0][0]
        # Compare only a few seconds around this edit, including any adjacent cuts.
        local = [(max(a, pivot - 5500), min(b, intervals[-1][1] + 5500))
                 for a, b in spans if b > pivot - 5500 and a < intervals[-1][1] + 5500]
        if not any(b == pivot for _, b in local):
            continue
        candidate, seams = _audio(wave, offset, local)
        t = next((pos for pos, (a, _) in seams.items() if a == pivot), None)
        if t is None:
            continue
        tried += 1
        first = _fit(candidate, t, target, WINDOWS[0])
        if first[0] > 0:
            continue
        second = _fit(candidate, t, target, WINDOWS[1])
        if second[0] > 0 or _score(baseline) == 0:
            continue
        # Both contexts must retain the neighbouring words. Prefer a quiet
        # boundary, and penalise moves that reach into the rejected take.
        energy = sum(ca._rms(wave, offset, x - 5, x + 5) for pair in intervals for x in pair)
        movement = abs(pivot - cut["startMs"]) + abs(intervals[-1][1] - cut["endMs"])
        score = energy + movement * 0.0008
        if issue["kind"] == "possible-truncation" and intervals[-1][1] < cut["endMs"]:
            # An onset with a missing consonant benefits from recovering
            # original pre-roll; shortening the previous word cannot restore it.
            score -= 0.08
        if best is None or score < best[0]:
            best = score, intervals, new_cuts, [first, second]
        if len(intervals) > 1:
            break
    if best is None:
        return {"tried": tried, "accepted": False}
    _, intervals, new_cuts, evidence = best
    _apply(item, cut, intervals, new_cuts)
    cleanup["removeSourceRangesMs"] = new_cuts
    return {"tried": tried, "accepted": True, "beforeMs": [cut["startMs"], cut["endMs"]],
            "afterMs": intervals, "evidence": evidence}


def _monitor(expected, wave, seams, cuts):
    joins = {0: "", len(wave) // 16: ""}
    for t, (a, b) in seams.items():
        joins[t] = ca._normal("".join(c.get("sourceText", "") for c in cuts
                                     if c["startMs"] < b and c["endMs"] > a))
    words = ca._recognize_part(wave, 0, len(wave) // 16)
    return ca.compare_output(expected, words, joins)


def _preview(item, body, wave, offset):
    cuts = item["cleanup"]["removeSourceRangesMs"]
    output, seams = _audio(wave, offset, _ranges(*body, cuts))
    target = ca._normal("".join(r["text"] for r in item["approvedSubtitles"]))
    return output, seams, _monitor(target, output, seams, cuts)


def optimize(item, rows, video, *, get_window=None):
    """Bounded audio-only feedback loop, before any full resolution encode."""
    cleanup = item["cleanup"]
    first = rows[item["startUtteranceIndex"]]["start_time"]
    last = rows[item["endUtteranceIndex"]]["end_time"]
    offset = max(0, first - 5000)
    wave = ca.pcm(video, offset, last - offset + 5000)
    cuts = cleanup["removeSourceRangesMs"]
    original_text = [r["text"] for r in item["approvedSubtitles"]]
    body, changes = _bounds(item, rows, wave, offset, first, last, cuts)
    audit = {"bodyMs": body, "edges": changes, "rounds": [], "version": 1}
    cleanup["autoSplice"] = audit
    cleanup["seamSmoothing"].update(audioFadeMs=FADE_MS)
    audit["valleys"] = _smooth(item, body, wave, offset)
    for turn in range(2):
        audio, joins, issues = _preview(item, body, wave, offset)
        events = []
        used = set()
        for issue in issues:
            t = issue["outputMs"]
            if t not in joins:
                continue
            a, b = joins[t]
            state, evidence = _classify(issue, audio, t)
            event = {"issue": issue, "state": state, "evidence": evidence}
            events.append(event)
            if state not in ("persistent", "inconsistent") or (a, b) in used:
                continue
            current = cleanup["removeSourceRangesMs"]
            cut = next((c for c in current if (c["startMs"], c["endMs"]) == (a, b)), None)
            if not cut or cut.get("autoRepaired"):
                continue
            used.add((a, b))
            proposal = _audition(item, body, wave, offset, cut, issue, evidence, bool(turn))
            event["priorEvidence"] = evidence
            event.update(proposal)
        audit["rounds"].append(events)
        if not any(e.get("accepted") for e in events):
            break
    if cleanup.get("shortPauseEnabled") and get_window is not None:
        short_pauses.propose(item, body, wave, offset, get_window)
        pauses = cleanup["shortPauseAudit"]
        if pauses["count"]:
            audio, joins, issues = _preview(item, body, wave, offset)
            proposed = {tuple(e["cutMs"]) for e in pauses["events"] if e["decision"] == "cut"}
            for issue in issues:
                t = issue["outputMs"]
                bounds = joins.get(t)
                if bounds in proposed and _classify(issue, audio, t)[0] not in (
                        "same-sound", "context-confirmed"):
                    short_pauses.restore(cleanup, bounds, "preview-reverted")
        print(f"[短停顿] D{item['index']} 压缩 {pauses['count']} 处，"
              f"共 {pauses['removedMs']}ms", flush=True)
    if original_text != [r["text"] for r in item["approvedSubtitles"]]:
        raise ca.CutAudioError("气口修复不得修改终稿文字")
    audit["removedMs"] = sum(c["endMs"] - c["startMs"] for c in cleanup["removeSourceRangesMs"])
    audit["repairs"] = sum(bool(e.get("accepted")) for group in audit["rounds"] for e in group)
    print(f"[气口自修] D{item['index']} 首尾调整 {len(changes)} 处，内部修复 {audit['repairs']} 处", flush=True)



def _db(wave, offset, t):
    return round(float(20 * np.log10(ca._rms(wave, offset, t - 6, t + 6) + 1e-7)), 1)


def _smooth(item, body, wave, offset):
    """Accept a quieter cut only when the same neighbouring sounds survive."""
    cleanup = item["cleanup"]
    audit = []
    for cut in list(cleanup["removeSourceRangesMs"]):
        if ca._vad(cut) or cut.get("autoRepaired"):
            continue
        cuts = cleanup["removeSourceRangesMs"]
        a, b = cut["startMs"], cut["endMs"]
        if a <= body[0] or b >= body[1]:
            continue
        for edge in (a, b):
            level = _db(wave, offset, edge)
            if level < -20:
                continue
            alt = min(range(edge - 45, edge + 46),
                      key=lambda t: _db(wave, offset, t) + abs(t - edge) * 0.12)
            quiet = _db(wave, offset, alt)
            if quiet > -24 or level - quiet < 8:
                continue
            k = cuts.index(cut)
            lower = cuts[k - 1]["endMs"] if k else body[0]
            upper = cuts[k + 1]["startMs"] if k + 1 < len(cuts) else body[1]
            pair = (alt, b) if edge == a else (a, alt)
            if not (lower + 120 <= pair[0] and pair[1] <= upper - 120
                    and pair[1] - pair[0] >= max(65, (b - a) * 0.7)):
                continue
            trial = _replace(cuts, cut, [pair])
            evidence = []
            for sequence in (cuts, trial):
                spans = _ranges(max(body[0], a - 3500), min(body[1], b + 3500), sequence)
                audio, seams = _audio(wave, offset, spans)
                t = next((t for t, bounds in seams.items() if bounds in ((a, b), pair)), None)
                if t is None:
                    break
                evidence.append([_snippet(audio, t, *window) for window in WINDOWS])
            # Compare the central syllables, allowing for unrelated differences
            # at the outer edges of the recognition window.
            accepted = len(evidence) == 2 and all(
                len(old) >= 8 and not _distance(phones(old[2:-2]), phones(new))
                and not _distance(phones(new[2:-2]), phones(old))
                for old, new in zip(*evidence))
            audit.append({"sourceMs": edge, "proposedMs": alt, "beforeDb": level,
                          "afterDb": quiet, "accepted": accepted})
            if accepted:
                _apply(item, cut, [pair], trial)
                cleanup["removeSourceRangesMs"] = trial
                break
    return audit


def _compact_proof(issue, spans, wave, video, audit):
    """Prove a substitution at a pure DBS gap from uncut, independent source audio."""
    if (not audit or not issue["expected"] or not issue["heard"]
            or issue["kind"] not in ("possible-truncation", "possible-residual")):
        return None
    t = issue["outputMs"]
    deleted = 0
    for first, last in audit["cuts"]:
        if round((first - deleted) * 1000 / audit["fps"]) == t:
            break
        deleted += last - first
    else:
        return None
    pair = next(((l, r) for l, r in pairwise(spans) if r["outputStartMs"] == t), None)
    if not pair or min(s["durationMs"] for s in pair) < 550:
        return None
    a, b = pair[0]["sourceEndMs"], pair[1]["sourceStartMs"]
    if a < 3200 or b <= a or abs((b - a) - (last - first) * 1000 / audit["fps"]) > 1:
        return None
    start = a - 3200
    original = ca.pcm(video, start, b - a + 6400)
    gap = original[(a - start) * 16:(b - start) * 16]
    if len(gap) != (b - a) * 16 or np.max(np.abs(gap)) > 10 ** (-30 / 20):
        return None
    scores = []
    for edge, lo, hi in ((a, -550, -15), (b, 15, 550)):
        raw = original[(edge + lo - start) * 16:(edge + hi - start) * 16]
        encoded = wave[(t + lo - 10) * 16:(t + hi + 10) * 16]
        scores.append(_correlation(raw, encoded))
    if min(scores) < 0.95:
        return None
    # Both windows must hear the same neighbouring syllables in the source.
    # A missing or extra word never qualifies for this substitution check.
    readings = []
    for before, after in WINDOWS:
        lo = a - before
        words = ca.recognize(original[(lo - start) * 16:(b + after - start) * 16], lo)
        # Token timestamps run into trailing silence. Allow 50 ms of alignment
        # jitter at the edges only; the waveform gate covers the entire gap.
        if any(a + 50 < (x + y) / 2 < b - 50 for _, x, y in words):
            return None
        left = "".join(c for c, x, y in words if a - 850 <= (x + y) / 2 <= a + 50)
        right = "".join(c for c, x, y in words if b - 50 <= (x + y) / 2 <= b + 850)
        if not left or not right:
            return None
        match = next((label for label in (issue["expected"], issue["heard"])
                      if phones(left)[-len(label):] == phones(label)
                      or phones(right)[:len(label)] == phones(label)), None)
        if not match:
            return None
        readings.append((match, left[-1], right[0]))
    if readings[0] != readings[1]:
        return None
    return {"sourceMs": [a, b], "flankCorrelations": scores, "sourceReadings": readings,
            "peakDb": round(float(20 * np.log10(np.max(np.abs(gap)) + 1e-9)), 2)}


def verify(check, wave, timing, video=None):
    """Re-listen to discrepancies in independent windows on the encoded audio."""
    checks = []
    for issue in check["issues"]:
        t = issue["outputMs"]
        spans = [s for s in timing["timeline"] if s["kind"] == issue["part"]]
        lo, hi = spans[0]["outputStartMs"], spans[-1]["outputEndMs"]
        state, evidence = _classify(issue, wave[lo * 16:hi * 16], t - lo)
        if state == "persistent" and video is not None:
            from pathlib import Path
            if Path(video).is_file():
                proof = original_proof(issue, spans, wave, video) or _compact_proof(
                    issue, spans, wave, video, timing.get("dbsCompactAudit"))
                if proof:
                    state = "verified-original-audio"
                    issue["sourceProof"] = proof
        # Keep the original hard gate. A repeatable extra filler or missing
        # word must not be sent to the editor as a routine finishing task.
        confirmed = state == "persistent" and bool(issue["expected"] or issue["heard"])
        checks.append({**issue, "decision": state, "evidence": evidence,
                       "blocking": issue["blocking"] or confirmed})
    check["findings"] = checks
    check["blocking"] = any(c["blocking"] for c in checks)
    check["resolvedAutomatically"] = sum(not c["blocking"] for c in checks)
    check["issues"] = [c for c in checks if c["blocking"]]
    return check


def retry_cut(item, timing, check, video):
    """One targeted retry from encoded evidence, never edit the previous MP4."""
    from copy import deepcopy
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from .config import FFMPEG_BIN

    if not check["blocking"] or "autoSplice" not in item["cleanup"]:
        return None
    candidate = deepcopy(item)
    audit = candidate["cleanup"]["autoSplice"]
    body = audit["bodyMs"]
    offset = max(0, body[0] - 1000)
    with TemporaryDirectory(prefix="splice-source-") as temp:
        if Path(video).is_dir():
            from .transcribe import extract_audio
            path = str(Path(temp) / "source.wav")
            extract_audio(str(video), str(FFMPEG_BIN), path)
            video = path
        wave = ca.pcm(video, offset, body[1] - offset + 1000)
    retry = []
    spans = [s for s in timing["timeline"] if s["kind"] == "body"]
    seams = {r["outputStartMs"]: (l["sourceEndMs"], r["sourceStartMs"])
             for l, r in pairwise(spans)}
    for issue in check["issues"]:
        t = issue["outputMs"]
        if t not in seams or issue["part"] != "body":
            continue
        cut = next((c for c in candidate["cleanup"]["removeSourceRangesMs"]
                    if (c["startMs"], c["endMs"]) == seams[t]), None)
        if not cut or ca._vad(cut):
            continue
        if cut.get("detector") == short_pauses.DETECTOR:
            short_pauses.restore(candidate["cleanup"], seams[t], "encoded-reverted")
            retry.append({"outputMs": t, "accepted": True, "restoredMs": list(seams[t])})
            continue
        attempt = _audition(candidate, body, wave, offset, cut, issue, issue["evidence"], True)
        retry.append({"outputMs": t, **attempt})
    if not any(event["accepted"] for event in retry):
        return None
    audit["encodedRetry"] = retry
    audit["removedMs"] = sum(c["endMs"] - c["startMs"]
                             for c in candidate["cleanup"]["removeSourceRangesMs"])
    return candidate



def _correlation(source, encoded):
    """Maximum waveform agreement with up to a few ms of decoder offset."""
    if len(source) < 640 or len(encoded) < len(source):
        return 0.0
    src = source.astype(np.float64)
    src -= src.mean()
    samples = encoded.astype(np.float64)
    samples -= samples.mean()
    power = np.r_[0, np.cumsum(samples * samples)]
    energy = power[len(src):] - power[:-len(src)]
    scores = np.correlate(samples, src, mode="valid")
    return round(float(np.max(scores / np.sqrt(np.maximum(energy * np.dot(src, src), 1e-12)))), 4)


def _source_token(issue, words, a, b, *, quiet_tail=False):
    """Find a disputed syllable, with neighbours, in a single uncut take."""
    text = issue["context"]
    i = issue["contextOffset"]
    expected, heard = issue["expected"], issue["heard"]
    if len(expected) != 1 or len(heard) != 1 or issue["kind"] != "possible-truncation":
        return None
    if any(text[k:k + 2] == text[k + 2:k + 4] for k in range(len(text) - 3)):
        return None
    keys = phones("".join(c for c, *_ in words))
    anchors = []
    for n, (c, start, end) in enumerate(words):
        if c not in (expected, heard) or start < a + 50 or end > b - 50:
            continue
        if min(start - a, b - end) > 500:
            continue
        left = right = 0
        for x, y in zip(reversed(phones(text[:i])), reversed(keys[:n])):
            if x != y:
                break
            left += 1
        for x, y in zip(phones(text[i + 1:]), keys[n + 1:]):
            if x != y:
                break
            right += 1
        # A wrong occurrence of a repeated phrase can also have a perfect
        # waveform match. For a source/transcript disagreement require two
        # matching retained syllables *between* the cut and this word.
        if c != expected:
            near_start = start - a < b - end
            if near_start and (left < 2 or words[n - 2][1] < a):
                continue
            # A complete phrase ending in a quiet tail can disagree with
            # the written wording. Preserve the speaker's original take.
            complete_tail = (quiet_tail and left >= 2 and words[n - 2][1] >= a
                             and (n + 1 == len(words) or words[n + 1][1] >= b))
            if not near_start and (right < 2 or words[n + 2][2] > b) and not complete_tail:
                continue
        if left + right >= 2 and max(left, right) >= 2:
            anchors.append((c, start, end))
    return anchors[0] if len(anchors) == 1 else None


def original_proof(issue, spans, wave, video):
    """Confirm source continuity for a substitution, never for missing or extra words."""
    if issue["kind"] != "possible-truncation" or len(issue["expected"]) != 1 or len(issue["heard"]) != 1:
        return None
    t = issue["outputMs"]
    for span in spans:
        if t not in (span["outputStartMs"], span["outputEndMs"]):
            continue
        a, b = span["sourceStartMs"], span["sourceEndMs"]
        edge = a if t == span["outputStartMs"] else b
        start = max(0, edge - 3400)
        original = ca.pcm(video, start, 6800)
        matches = []
        for before, after in ((2600, 3100), (3300, 2450)):
            lo = max(start, edge - before)
            words = ca.recognize(original[(lo - start) * 16:(edge + after - start) * 16], lo)
            quiet_tail = edge == b and all(
                ca._rms(original, start, k, k + 10) < 0.014 for k in range(b - 50, b, 10))
            token = _source_token(issue, words, a, b, quiet_tail=quiet_tail)
            if not token:
                break
            matches.append(token)
        if (len(matches) != 2 or matches[0][0] != matches[1][0]
                or abs(matches[0][1] - matches[1][1]) > 65):
            continue
        lo = min(v[1] for v in matches) - 30
        hi = max(v[2] for v in matches) + 30
        if lo < a + 15 or hi > b - 15:
            continue
        pos = span["outputStartMs"] + lo - a
        score = _correlation(original[(lo - start) * 16:(hi - start) * 16],
                             wave[(pos - 9) * 16:(pos + hi - lo + 9) * 16])
        if score >= 0.90:
            return {"sourceMs": [lo, hi], "outputMs": pos, "correlation": score,
                    "sourceWords": [m[0] for m in matches]}
    return None
