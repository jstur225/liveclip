"""Local acoustic checks for approved edits. All timestamps are milliseconds."""
import re
import subprocess
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import FFMPEG_BIN
from .core.utils import is_punct


class CutAudioError(RuntimeError):
    pass


def _normal(text):
    value = "".join(c for c in text.lower() if not is_punct(c))
    value = value.replace("ta", "他").translate(str.maketrans("她它诶唉欸", "他他哎哎哎"))
    digits = "零一二三四五六七八九"

    def number(match):
        s = match.group()
        if len(s) != 2 or s[0] == "0":
            return "".join(digits[int(d)] for d in s)
        return ("" if s[0] == "1" else digits[int(s[0])]) + "十" + (
            digits[int(s[1])] if s[1] != "0" else "")

    return re.sub("[0-9]+", number, value)


def pcm(path, start, length):
    import numpy as np

    try:
        result = subprocess.run(
            [FFMPEG_BIN, "-v", "error", "-ss", str(start / 1000), "-i", str(path),
             "-vn", "-t", str(length / 1000), "-ar", "16000", "-ac", "1", "-f", "f32le", "-"],
            capture_output=True, timeout=120, check=True)
    except subprocess.SubprocessError as exc:
        raise CutAudioError(f"气口取音失败 {path} {start}ms") from exc
    wave = np.frombuffer(result.stdout, dtype="<f4").copy()
    if not wave.size:
        raise CutAudioError(f"气口取音失败 {path} {start}ms")
    return wave


@lru_cache(maxsize=1)
def _model():
    import yaml
    from funasr import AutoModel

    from .subtitle_asr import ParaformerRecognizer

    directory = ParaformerRecognizer().model_dir
    # Supply the setting at construction: FunASR resets runtime kwargs between
    # calls. Random dither can move a word when sample order changes.
    config = yaml.safe_load((Path(directory) / "config.yaml").read_text(encoding="utf8"))
    frontend = dict(config["frontend_conf"], dither=0.0)
    model = AutoModel(model=directory, device="cpu", frontend_conf=frontend,
                      disable_update=True, disable_pbar=True, ncpu=5)
    if model.kwargs["frontend"].dither != 0:
        raise CutAudioError("本地语音模型未能关闭随机加噪")
    return model


def recognize(wave, start):
    result = _model().generate(input=wave, cache={}, batch_size_s=30,
                               output_timestamp=True, disable_pbar=True)[0]
    words = result["text"].split()
    times = result.get("timestamp", [])
    if len(words) != len(times):
        raise CutAudioError("Paraformer 返回的词和时间戳数量不一致")
    return [(c, start + int(a), start + int(b))
            for word, (a, b) in zip(words, times) for c in _normal(word)]


def window_start(ms):
    return max(0, ((ms + 1000) // 2000) * 2000 - 4000)


def _vad(cut):
    return cut.get("detector") == "FSMN-VAD" or str(cut.get("reason", "")).startswith("FSMN-VAD")


def _manual(cleanup, utterances):
    for cut in cleanup.get("removeSourceRangesMs") or []:
        if not _vad(cut):
            yield dict(cut)
    for cut in cleanup.get("removeUtteranceRanges") or []:
        i, j = cut["startUtteranceIndex"], cut["endUtteranceIndex"]
        yield dict(cut, startMs=utterances[i]["start_time"], endMs=utterances[j]["end_time"],
                   sourceText="".join(u["text"] for u in utterances[i:j + 1]))
    for cut in cleanup.get("removeWordRanges") or []:
        i = cut["startUtteranceIndex"]
        j = cut.get("endUtteranceIndex", i)
        yield dict(cut, startMs=utterances[i]["words"][cut["startWordIndex"]]["start_time"],
                   endMs=utterances[j]["words"][cut["endWordIndex"]]["end_time"])


def pause_target(left, right):
    """Desired combined quiet time. Never synthesize silence or shorten speech."""
    if right.startswith(("注意", "记住", "最重要", "重点", "千万", "一定要")):
        return "emphasis", 200
    if right.startswith(("但是", "不过", "然而", "所以", "反过来", "接下来")):
        return "turn", 160
    if left.rstrip().endswith(("。", "！", "？", "；", "!", "?")):
        return "sentence", 130
    return "phrase", 60


def _context(rows, cut, end):
    key = "endMs" if end else "startMs"
    i = cut.get("utteranceIndex", cut.get("endUtteranceIndex" if end else "startUtteranceIndex"))
    if i is None or (end and "globalSourceCharRange" in cut):
        point = cut[key] - int(end)
        i = min(range(len(rows)), key=lambda k: max(
            rows[k]["start_time"] - point, point - rows[k]["end_time"] + 1, 0))
    row = rows[i]
    text = row["text"]
    if "sourceCharRange" in cut and "utteranceIndex" in cut:
        n = cut["sourceCharRange"][int(end)] + int(end)
    elif "startWordIndex" in cut:
        n = sum(len([c for c in w["text"] if not is_punct(c)])
                for w in row["words"][:cut["endWordIndex" if end else "startWordIndex"] + int(end)])
    elif "startUtteranceIndex" in cut:
        n = len(text) if end else 0
    else:
        from .subtitle_reader import _timed_characters
        n = sum((t["startMs"] + t["endMs"]) / 2 < cut[key] for t in _timed_characters(row))
    positions = [j for j, char in enumerate(text) if not is_punct(char)]
    pivot = positions[n] if n < len(positions) else len(text)
    left = "".join(u["text"] for u in rows[max(0, i - 3):i]) + text[:pivot]
    right = text[pivot:] + "".join(u["text"] for u in rows[i + 1:i + 4])
    return left, right


def _match(left, right, words, guess, end):
    """Locate a split with support on both sides, including repeated fillers."""
    before, after = _normal(left)[-10:], _normal(right)[:10]
    heard = "".join(w[0] for w in words)
    scores = []
    for split in range(len(words) + 1):
        prev = words[split - 1][2] if split else None
        nxt = words[split][1] if split < len(words) else None
        edge = prev if end else nxt
        if edge is None or abs(edge - guess) > 2600 or (prev is not None and nxt is not None and nxt < prev):
            continue
        a = heard[max(0, split - len(before)):split]
        b = heard[split:split + len(after)]
        hits = 0
        support = 0
        for expected, actual in ((before[::-1], a[::-1]), (after, b)):
            support += sum(block.size for block in
                           SequenceMatcher(None, expected, actual, autojunk=False).get_matching_blocks())
            for x, y in zip(expected[:4], actual):
                if x != y:
                    break
                hits += 1
        distance = abs(edge - guess)
        if prev is not None and nxt is not None and prev <= guess <= nxt:
            distance = 0
        if distance > 900 and (support < 6 or hits < 4):
            continue
        score = support + hits * 1.7 - distance / 260
        scores.append((score, support, hits, prev, nxt))
    if not scores:
        raise CutAudioError(f"{guess}ms 附近没有可用原音字界")
    _, support, hits, prev, nxt = max(scores, key=lambda x: x[0])
    if support < 3 or hits < 2:
        raise CutAudioError(f"{guess}ms 附近原音与字幕无法可靠对齐")
    return prev, nxt, support, hits


def _rms(wave, start, a, b):
    import numpy as np

    samples = wave[max(0, (a - start) * 16):max(0, (b - start) * 16)]
    return float(np.sqrt(np.mean(samples ** 2))) if samples.size else 1.0


def _edge(wave, start, match, end, budget):
    prev, nxt, support, hits = match
    anchor = prev if end else nxt
    gap = max(0, nxt - prev) if prev is not None and nxt is not None else 0
    # Paraformer often allocates a complete inter-word pause to one syllable.
    # Use actual short-time energy to find the local valley, within 35 ms.
    center = anchor
    if gap:
        center = max(prev, nxt - budget) if end else min(nxt, prev + budget)
    low, high = center - 35, center + 35
    if gap:
        low, high = max(prev, low), min(nxt, high)
    low = max(low, start)
    high = min(high, start + len(wave) // 16)
    candidates = range(low, high + 1, 2)
    if not candidates:
        raise CutAudioError(f"{anchor}ms 超出原声窗口")
    best = min(candidates, key=lambda t: _rms(wave, start, t - 5, t + 5) *
               (1 + abs(t - center) / 20) + abs(t - center) * 0.00008)
    return best, {"asrMs": anchor, "cutMs": best, "support": support, "adjacentHits": hits,
                  "gapMs": gap, "rms": round(_rms(wave, start, best - 5, best + 5), 5)}


def _retime_rows(rows, changes):
    # Move only the edges of spans adjacent to an approved deletion.
    for row in rows:
        for span in row.get("sourceSpans") or []:
            for old, new in changes:
                if ("globalSourceCharRange" not in old
                        and old.get("utteranceIndex") != row["utteranceIndex"]):
                    continue
                if span["endMs"] == old["startMs"]:
                    span["endMs"] = min(row["sourceEndMs"], new["startMs"])
                if span["startMs"] == old["endMs"]:
                    span["startMs"] = max(row["sourceStartMs"], new["endMs"])
            if span["startMs"] >= span["endMs"]:
                raise CutAudioError(f"气口调整覆盖了终稿 U{row['utteranceIndex']}，需要复核")


def _islands(cuts, rows, protected, get_window):
    events = []
    merged = []
    for cut in sorted(cuts, key=lambda x: x["startMs"]):
        if merged:
            previous = merged[-1]
            a, b = previous["endMs"], cut["startMs"]
            if 0 < b - a <= 150:
                spans = [s for r in rows for s in (r.get("sourceSpans") or [
                    {"startMs": r["sourceStartMs"], "endMs": r["sourceEndMs"]}])]
                keep = any(s["startMs"] < b and s["endMs"] > a for s in spans + protected)
                start = window_start(a)
                wave, _ = get_window(start)
                quiet = all(_rms(wave, start, t, min(t + 10, b)) < 0.012
                            for t in range(a, b, 10))
                bridge = quiet and not keep
                events.append({"startMs": a, "endMs": b, "quiet": quiet,
                               "protected": keep, "bridged": bridge})
                if bridge:
                    previous["endMs"] = b
            if cut["startMs"] <= previous["endMs"]:
                previous["endMs"] = max(previous["endMs"], cut["endMs"])
                continue
        merged.append(dict(cut))
    return merged, events


def _reconcile_pauses(cleanup, ranges):
    """Account for VAD margin separately from any overlapping manual cut."""
    audit = cleanup.get("noSpeechReconciliation")
    if not audit:
        return
    kept = 0
    for event in audit["events"]:
        duration = 0
        for span in event["resultingDeletionRanges"]:
            cut = ranges[span["startMs"], span["endMs"]]
            duration += cut["targetPauseMs"]
            span.update(startMs=cut["startMs"], endMs=cut["endMs"])
        event["accounting"]["keptPauseMs"] = duration
        event["accounting"]["appliedDeletionMs"] -= duration
        kept += duration
    audit["keptPauseMs"] = kept
    audit["appliedDeletionMs"] -= kept
    cleanup["noSpeechDetection"].update(removedMs=audit["appliedDeletionMs"],
                                        keepNoSpeechMs=kept, pausePolicy="dynamic")
    if audit["candidateMs"] != (audit["appliedDeletionMs"] + kept +
                                audit["verifiedSpeechProtectedMs"] + audit["discardedShortResidualMs"]):
        raise CutAudioError("动态留白后无语音区间时长不守恒")


def refine_item(item, utterances, get_window):
    cleanup = item["cleanup"]
    rows = item["approvedSubtitles"]
    changes = []
    for cut in _manual(cleanup, utterances):
        left, first = _context(utterances, cut, False)
        last, right = _context(utterances, cut, True)
        kind, target = pause_target(left, _normal(right))
        updated = dict(cut)
        checks = {}
        for end, key, context in ((False, "startMs", (left, first)), (True, "endMs", (last, right))):
            guess = cut[key]
            if ((not end and guess <= utterances[item["startUtteranceIndex"]]["start_time"])
                    or (end and guess >= utterances[item["endUtteranceIndex"]]["end_time"])):
                checks[key] = {"cutMs": guess, "reason": "body-boundary"}
                continue
            start = window_start(guess)
            # Retry uncertain alignments against real audio with shifted
            # context before escalating. Never fall back to estimated stamps.
            for window in dict.fromkeys([start, max(0, guess - 2950), max(0, guess - 5050)]):
                wave, words = get_window(window)
                try:
                    match = _match(*context, words, guess, end)
                    updated[key], checks[key] = _edge(wave, window, match, end, target // 2)
                    if window != start:
                        checks[key]["recoveredWindowMs"] = window
                    break
                except CutAudioError as exc:
                    failed = exc
            else:
                raise failed
        if updated["endMs"] - updated["startMs"] < cleanup.get("minRemovalMs", 20):
            raise CutAudioError(f"{cut['startMs']}ms 删除区间过短或倒置，请复核 {cut.get('sourceText')}")
        updated["boundaryRefinement"] = {
            "originalStartMs": cut["startMs"], "originalEndMs": cut["endMs"],
            "type": kind, "targetPauseMs": target, "edges": checks}
        changes.append((cut, updated))
    _retime_rows(rows, changes)
    cuts = [new for _, new in changes]
    vad_ranges = {}
    for raw in cleanup.get("removeSourceRangesMs", []):
        if _vad(raw):
            left = [r["text"] for r in rows if r["sourceEndMs"] <= raw["startMs"]]
            right = [r["text"] for r in rows if r["sourceStartMs"] >= raw["endMs"]]
            kind, target = pause_target(left[-1] if left else "", _normal(right[0]) if right else "")
            cuts.append(dict(raw, startMs=raw["startMs"] + target // 2,
                             endMs=raw["endMs"] - target // 2,
                             targetPauseMs=target, pauseType=kind))
            vad_ranges[raw["startMs"], raw["endMs"]] = cuts[-1]
    _reconcile_pauses(cleanup, vad_ranges)
    merged, events = _islands(cuts, rows, cleanup.get("protectedSpeechIslands", []), get_window)
    for row in rows:
        spans = row.get("sourceSpans") or [{"startMs": row["sourceStartMs"], "endMs": row["sourceEndMs"]}]
        if all(any(c["startMs"] <= s["startMs"] and c["endMs"] >= s["endMs"]
                   for c in merged) for s in spans):
            raise CutAudioError(f"气口调整覆盖整条终稿 U{row['utteranceIndex']}，请复核")
    cleanup.update(removeUtteranceRanges=[], removeWordRanges=[], removeSourceRangesMs=merged,
                   maxResidualIslandMs=0, minKeptSpanMs=1)
    cleanup["acousticAudit"] = {"version": 1, "edits": cuts, "islands": events,
                                "removedMs": sum(c["endMs"] - c["startMs"] for c in merged)}
    cleanup["seamSmoothing"] = {"audioFadeMs": 10, "videoTransition": "hard-cut"}


def refine_plan(plan, source, video):
    ordinary = [p for p in plan if "wholeSourceRange" not in p]
    if not ordinary:
        return
    with TemporaryDirectory(prefix="liveclip-audio-") as temp:
        if Path(video).is_dir():
            from .transcribe import extract_audio
            audio = str(Path(temp) / "audio.wav")
            extract_audio(str(video), str(FFMPEG_BIN), audio)
            video = audio

        @lru_cache(maxsize=48)
        def get_window(t):
            wave = pcm(video, t, 8000)
            return wave, recognize(wave, t)

        for item in ordinary:
            try:
                from .auto_splice import optimize

                refine_item(item, source["result"]["utterances"], get_window)
                optimize(item, source["result"]["utterances"], video, get_window=get_window)
            except CutAudioError as exc:
                raise CutAudioError(f"D{item['index']} {exc}") from exc


def output_timing(resolved):
    timing = {"timeline": resolved["editPlan"]["timeline"],
              "hookText": "".join(c["text"] for c in resolved["captions"] if c.get("part") == "hook")}
    audit = resolved.get("cleanup", {}).get("dbsCompactAudit")
    if audit:
        timing["dbsCompactAudit"] = audit
    return timing


def _recognize_part(wave, first, last):
    words = []
    for t in range(first, last, 9000):
        lower, upper = max(first, t - 1400), min(last, t + 10400)
        chunk = wave[lower * 16:upper * 16]
        if len(chunk) < 1600:
            continue
        for token in recognize(chunk, lower):
            if t <= (token[1] + token[2]) / 2 < min(t + 9000, last):
                words.append(token)
    if not words:
        raise CutAudioError(f"剪后 {first}–{last}ms 未识别到语音")
    return words


def compare_output(expected, words, joins):
    """Only flag discrepancies near an actual output seam, never edit the transcript."""
    heard = "".join(w[0] for w in words)
    events = []
    for op, a, b, i, j in SequenceMatcher(None, expected, heard, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        start = words[i][1] if i < len(words) else words[-1][2]
        end = words[j - 1][2] if j > i else start
        if op == "delete" and i:
            start = words[i - 1][2]
        join = min(joins, key=lambda t: max(start - t, t - end, 0))
        if max(start - join, join - end) > 280:
            continue
        missing, extra = expected[a:b], heard[i:j]
        deleted = joins[join]
        if extra and (extra in deleted or all(c in "啊嗯哦哎呃唔诶欸" for c in extra)):
            kind = "possible-residual"
        elif op == "delete":
            kind = "possible-omission"
        else:
            kind = "possible-truncation" if op == "replace" else "extra-speech"
        # Require matching flanks and several consecutive characters to block
        # publication. Single syllables and homophones are listening cues.
        confident = (a >= 3 and i >= 3 and expected[a - 3:a] == heard[i - 3:i]
                     and len(expected) - b >= 3 and expected[b:b + 3] == heard[j:j + 3])
        block = confident and ((op == "delete" and len(missing) >= 4)
                               or (op == "insert" and len(extra) >= 3 and extra in deleted))
        events.append({"outputMs": join, "kind": kind, "expected": missing, "heard": extra,
                       "context": expected[max(0, a - 6):b + 6], "contextOffset": min(a, 6), "blocking": block})
    return events


def check_output(item, path, timing, *, video=None):
    timeline = timing["timeline"]
    duration = timeline[-1]["outputEndMs"]
    wave = pcm(path, 0, duration + 500)
    if abs(len(wave) / 16 - duration) > 150:
        raise CutAudioError(f"剪后音轨长度与实际剪辑时间轴偏差超过150ms {path}")
    edits = item["cleanup"]["acousticAudit"]["edits"]
    issues, parts = [], []
    for kind in ("hook", "body"):
        spans = [s for s in timeline if s["kind"] == kind]
        if not spans:
            if kind == "body":
                raise CutAudioError("成片缺少正文时间轴")
            continue
        first, last = spans[0]["outputStartMs"], spans[-1]["outputEndMs"]
        expected = _normal(timing["hookText"] if kind == "hook" else
                           "".join(r["text"] for r in item["approvedSubtitles"]))
        if not expected:
            raise CutAudioError(f"剪后 {kind} 缺少对照文本")
        words = _recognize_part(wave, first, last)
        joins = {first: "", last: ""}
        for left, right in pairwise(spans):
            joins[right["outputStartMs"]] = _normal("".join(
                e.get("sourceText", "") for e in edits if e["startMs"] < right["sourceStartMs"]
                and e["endMs"] > left["sourceEndMs"]))
        issues.extend(dict(issue, part=kind) for issue in compare_output(expected, words, joins))
        parts.append({"part": kind, "checkedMs": sorted(joins), "expected": expected,
                      "heard": "".join(w[0] for w in words)})
    check = {"index": item["index"], "file": Path(path).name, "parts": parts,
             "issues": issues, "blocking": any(e["blocking"] for e in issues)}
    if "autoSplice" in item["cleanup"]:
        from .auto_splice import verify
        return verify(check, wave, timing, video)
    return check
