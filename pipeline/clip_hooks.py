"""Source-only, <=5 second hooks, including phrases inside a long ASR row."""
from __future__ import annotations

import re

from .core.utils import is_punct, ms_to_clock


class HookError(ValueError):
    pass


def _phrase_times(row: dict, quote: str) -> tuple[int, int]:
    text = row["text"]
    offset = text.find(quote)
    if offset < 0 or text.find(quote, offset + 1) >= 0:
        raise HookError("高光短句必须是对应原文中唯一的连续原话")
    timed = []
    for word in row.get("words") or []:
        chars = [c for c in str(word.get("text") or "") if not is_punct(c)]
        a, b = int(word["start_time"]), int(word["end_time"])
        if not chars or b <= a:
            continue
        for j, char in enumerate(chars):
            timed.append((char, round(a + (b-a)*j/len(chars)), round(a + (b-a)*(j+1)/len(chars))))
    if "".join(c for c in text if not is_punct(c)) != "".join(c for c, _, _ in timed):
        raise HookError("高光短句缺少与原话一致的字词时间轴，不能推造时间")
    a = sum(not is_punct(c) for c in text[:offset])
    count = sum(not is_punct(c) for c in quote)
    if not count:
        raise HookError("高光不能只有标点")
    return timed[a][1], timed[a + count - 1][2]


def normalize_hook(value: dict | None, start: int, end: int, utterances: list) -> dict | None:
    if value in (None, {}):
        return None
    try:
        a, b = int(value["startUtteranceIndex"]), int(value["endUtteranceIndex"])
    except (TypeError, ValueError, KeyError):
        raise HookError("hook 起止 U 编号无效") from None
    if not start <= a <= b <= end or b-a >= 3:
        raise HookError("hook 必须是片段内连续1~3句")
    result = {"startUtteranceIndex": a, "endUtteranceIndex": b,
              "reason": str(value.get("reason") or "片内原话高光").strip()}
    if value.get("quote") is not None:
        if a != b or not isinstance(value["quote"], str) or not value["quote"].strip():
            raise HookError("句内高光须来自单个U的非空连续原话")
        quote = value["quote"].strip()
        source_start, source_end = _phrase_times(utterances[a], quote)
        if not utterances[a]["start_time"] <= source_start < source_end <= utterances[a]["end_time"]:
            raise HookError("高光字词时间轴越过原句范围")
        result.update(quote=quote, sourceStartMs=source_start, sourceEndMs=source_end)
    else:
        if value.get("sourceStartMs") is not None or value.get("sourceEndMs") is not None:
            raise HookError("精确高光必须附原话quote，不能只提交时间")
        source_start, source_end = utterances[a]["start_time"], utterances[b]["end_time"]
    if not 0 < source_end-source_start <= 5000:
        raise HookError("hook 实际时长不能超过5秒")
    if source_start - utterances[start]["start_time"] < 5000:
        raise HookError("hook 不能来自正文前5秒，避免片头内容重复")
    return result


def hook_rows(hook: dict, utterances: list) -> list[dict]:
    a, b = hook["startUtteranceIndex"], hook["endUtteranceIndex"]
    if "quote" in hook:
        return [{"index": a, "startTime": hook["sourceStartMs"],
                 "endTime": hook["sourceEndMs"], "text": hook["quote"]}]
    return [{"index": i, "startTime": utterances[i]["start_time"],
             "endTime": utterances[i]["end_time"], "text": utterances[i]["text"]}
            for i in range(a, b+1)]


def highlight_text(hook: dict, utterances: list) -> str:
    # Keep the parent row's timestamp: Feishu's full transcript remains untouched.
    return "\n".join(f"[{ms_to_clock(utterances[row['index']]['start_time'], with_ms=False)}] {row['text']}"
                     for row in hook_rows(hook, utterances))


def eligible_hooks(start: int, end: int, utterances: list) -> list[dict]:
    """Enumerate real legal spans; the model selects IDs rather than inventing cuts."""
    result, seen = [], set()
    def add(value):
        try:
            hook = normalize_hook(value, start, end, utterances)
        except HookError:
            return
        rows = hook_rows(hook, utterances)
        key = (rows[0]["startTime"], rows[-1]["endTime"])
        if key in seen:
            return
        seen.add(key)
        result.append({"id": f"H{len(result)+1}", "hook": hook,
                       "durationMs": key[1]-key[0], "source": rows})
    for a in range(start, end+1):
        for b in range(a, min(a+3, end+1)):
            add({"startUtteranceIndex": a, "endUtteranceIndex": b})
        text = utterances[a]["text"]
        clauses = list(re.finditer(r"[^。！？；，,!?;]+[。！？；，,!?;]*", text))
        for j, clause in enumerate(clauses):
            for k in range(j, min(j+2, len(clauses))):
                quote = text[clause.start():clauses[k].end()].strip()
                if sum(not is_punct(c) for c in quote) >= 4:
                    add({"startUtteranceIndex": a, "endUtteranceIndex": a, "quote": quote})
    return result
