"""Bounded search of legal source hooks. Does not change a clip's body."""
from __future__ import annotations

from .clip_hooks import eligible_hooks, hook_rows
from .isolated_agent import IsolatedAgentError, input_bytes


INSTRUCTIONS = """为已经拍完的直播切片寻找原话高光，不写稿、不改写、不补录、不改变正文范围。
所有options都已经过程序校验：来自同一片段，连续原话、<=5秒。只从给定id选择最多3个，
按对相关目标观众的第一两句话吸引力排序。一个问题、悬念、反差、情绪或明确用途即可，
不要求吸引所有人、不要求5秒内讲完整个观点。不要选只有“Ta/这个/所以”而没有具体内容的口头话；
代词或尚未介绍产品名不自动排除，有可辨认的比较、后果、冲突或问题即可候选。
同时考虑高光播完会接回bodyBeginning，避免明显误导或接不上的指代。若无适合项返回空数组。
返回JSON：{"choices":["H编号"],"reason":"选择或无合格项的具体理由"}。不要返回新时间或新文案。"""


def select_hooks(candidate: dict, utterances: list, call, *, prefix: str, budget: int,
                 takeaway: str | None = None) -> tuple[list, dict, list]:
    a, b = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
    bank = eligible_hooks(a, b, utterances)
    current = candidate.get("hook")
    if current:
        rows = hook_rows(current, utterances)
        key = (rows[0]["startTime"], rows[-1]["endTime"])
        bank = [x for x in bank if (x["source"][0]["startTime"], x["source"][-1]["endTime"]) != key]
    by_id = {item["id"]: item for item in bank}
    base = {"account": candidate["account"], "title": candidate.get("publishTitle"),
            "bodyBeginning": [u["text"] for u in utterances[a:min(b+1, a+3)]],
            "bodyRange": [a, b]}
    instructions = INSTRUCTIONS
    if takeaway is not None:
        base["bodyTakeaway"] = takeaway
        instructions += "\n高光须引向正文已审出的收获，不能用无关的旁支话题制造悬念。"
    options = [{"id": item["id"], "durationMs": item["durationMs"],
                "text": "".join(row["text"] for row in item["source"])} for item in bank]
    pages, page = [], []
    for option in options:
        if input_bytes(instructions, {**base, "options": [*page, option]}) > budget:
            if not page:
                raise IsolatedAgentError("单个高光选项超过输入预算，未截断")
            pages.append(page)
            page = []
        page.append(option)
    if page:
        pages.append(page)
    sessions, selected, page_audits = [], [], []

    def choose(task, values):
        material = {**base, "options": values}
        receipt = call(task, instructions, material)
        sessions.append(receipt["sessionId"])
        def validate(result):
            choices = result.get("choices")
            allowed = {v["id"] for v in values}
            if (not isinstance(choices, list) or len(choices) > 3
                    or any(not isinstance(x, str) or x not in allowed for x in choices)
                    or len(set(choices)) != len(choices)
                    or not str(result.get("reason") or "").strip()):
                raise IsolatedAgentError("高光重选只能返回本页最多3个唯一合法id和理由")
            return choices
        try:
            choices = validate(receipt["result"])
        except IsolatedAgentError as error:
            # IDs are tiny; keep the retry within exactly the same bounded page.
            retry_material = {**material, "validationError": str(error)}
            if input_bytes(instructions, retry_material) > budget:
                raise
            receipt = call(task + "-schema2", instructions, retry_material)
            sessions.append(receipt["sessionId"])
            choices = validate(receipt["result"])
        page_audits.append({"task": task, "sessionId": receipt["sessionId"], "choices": choices,
                            "reason": receipt["result"]["reason"]})
        return choices

    for number, values in enumerate(pages, 1):
        selected.extend(choose(f"{prefix}hooks-{candidate['topicIndex']:04d}-{number:02d}", values))
    if len(selected) > 3:
        # Progressive tournament stays bounded even for an unusually dense source.
        finalists = []
        for number in range(0, len(selected), 3):
            ids = list(dict.fromkeys([*finalists, *selected[number:number+3]]))
            values = [next(v for v in options if v["id"] == key) for key in ids]
            finalists = choose(f"{prefix}hookfinal-{candidate['topicIndex']:04d}-{number//3:02d}", values)
        selected = finalists
    return [by_id[key]["hook"] for key in selected], {
        "bodyRange": [a, b], "legalOptionCount": len(bank), "pages": page_audits,
        "selectedIds": selected}, sessions
