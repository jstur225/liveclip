"""月运语义提示与分镜。候选仅供导演读稿，绝不改动原话。"""

import re

from .workflow import WorkflowError

# Key, visible change, evidence, incompatible direction, foley.
ACTIONS = {
    "study": (
        "卷轴展开，朱笔勾出一行",
        r"复盘|学习|钻研|总结经验|回顾|深挖",
        r"放弃学习|停止复盘",
        "paper",
    ),
    "steady": (
        "青瓷盏里起波，涟漪渐平",
        r"守住|稳住|稳守|沉住|冷静|平静|放慢|稳定情绪",
        r"不再稳守|放弃稳守",
        "water",
    ),
    "pace": (
        "旁舟加速远去，主舟仍缓行",
        r"(?:不必|不要|别|不宜|拒绝|避免).{0,5}(?:跟风|内卷|冲刺|攀比)|自己.{0,3}节奏|少对比",
        r"必须冲刺|加快脚步",
        "water",
    ),
    "join": (
        "两块榫卯靠拢，嵌合成一体",
        r"合作|协作|联手|携手|配合|共同完成",
        r"终止|拒绝|取消|停止|解除|避免|各做各的",
        "wood",
    ),
    "save": (
        "散落的铜钱逐枚收入锦囊",
        r"储蓄|攒钱|存钱|积蓄|节省|存起来|省钱",
        r"花光|散财|入不敷出",
        "coin",
    ),
    "prune": (
        "繁枝剪去旁杈，留下主芽",
        r"精简|筛选|断舍离|做减法|减少无效|取舍|舍弃",
        r"增加投入|扩大规模",
        "wood",
    ),
}
ROLES = ("开场", "总览", "展开", "举例", "提醒", "收束", "互动")
CUES = (
    ("互动", r"关注|评论区|留言|告诉我|小程序"),
    ("举例", r"举个例|比方|举例|比如|例如"),
    ("收束", r"总结一下|最后|总结来说|总之|总的来说"),
    ("提醒", r"注意|慎重|小心|不宜|不要|不必|避免|谨防"),
    ("展开", r"工作上|事业上|财运|关系中|在感情|在搞米|在健康"),
    ("总览", r"上旬|中旬|下旬|月初|月中|月末|整体来看"),
    ("开场", r"大家好|我是.{0,6}老师"),
)


def matches(kind, text):
    _, evidence, conflict, _ = ACTIONS[kind]
    clean = re.sub(r"\s", "", text)
    found = re.search(evidence, clean)
    if not found or re.search(conflict, clean):
        return False
    return not re.search(
        r"(?:不|别|没|无需|不能|不要|不宜|不再|不适合|不建议|不需要|避免|切忌|放弃|取消|停止|拒绝)(?:去|再|继续|盲目|急于|进行|和别人|与人|跟人|跟别人)*$",
        clean[: found.start()],
    )


def analyze(subs):
    hints = []
    for i, sub in enumerate(subs):
        text = sub["text"]
        role = next((r for r, pattern in CUES if re.search(pattern, text)), None)
        actions = [k for k in ACTIONS if evidence_matches(k, subs, i)]
        flags = re.findall(
            r"不必|不要|不宜|可能|建议|如果|但是|而是|未必|先|再|才|别", text
        )
        if role or actions or flags:
            hints.append(
                {"index": i, "role": role, "actions": actions, "qualifiers": flags}
            )
    return hints


def evidence_matches(kind, subs, i):
    text = subs[i]["text"]
    if not matches(kind, text):
        return False
    # A line break can split a negation from the verb.
    if i and subs[i]["sourceStartMs"] - subs[i - 1]["sourceEndMs"] < 450:
        tail = re.search(
            r"(?:不要|不宜|不能|不再|不建议|避免|停止|拒绝|别|不必|切忌|不适合|取消|不)$",
            subs[i - 1]["text"].strip(),
        )
        if tail:
            return matches(kind, tail[0] + text)
    return True


def need(ok, message):
    if not ok:
        raise WorkflowError(message)


def check_beats(beats, subs):
    last = -1
    need(isinstance(beats, list) and beats, "请按完整讲稿划分表达阶段")
    for b in beats:
        need(
            isinstance(b, dict)
            and set(b) == {"first", "role", "intent"}
            and type(b["first"]) is int
            and last < b["first"] < len(subs)
            and b["role"] in ROLES
            and isinstance(b["intent"], str)
            and 0 < len(b["intent"].strip()) <= 120,
            "分镜阶段需按首句编号递增，说明听众应理解的变化",
        )
        last = b["first"]
    need(beats[0]["first"] == 0, "分镜须从首句开始")


def check_story(event, beats, subs):
    story = event["story"]
    fields = ("before", "action", "after", "silent")
    need(
        isinstance(story, dict)
        and set(story) == {"kind", "cue", "atMs", "finishMs", *fields}
        and isinstance(story["kind"], str)
        and (
            story["kind"] in ACTIONS
            or (story["kind"] == "original" and "stage" in event)
        )
        and "mode" not in event
        and event["motif"] == "ink",
        "情景分镜须选择可渲染动作，不能叠加其他题字模式",
    )
    need(
        all(
            isinstance(story[f], str) and 3 <= len(story[f].strip()) <= 100
            for f in fields
        )
        and len({story[f].strip() for f in fields}) == 4,
        "写清不同的前态、动作、结果及遮字验收问题",
    )
    start, end = event["startMs"], event["endMs"]
    cue, at, finish = story["cue"], story["atMs"], story["finishMs"]
    need(
        beats
        and all(type(t) is int for t in (cue, at, finish))
        and 0 <= cue < len(subs)
        and start + 500 <= at
        and at + 850 <= finish <= end - 750,
        "分镜需留出前态 500ms、动作 850ms、结果 750ms",
    )
    sub = subs[cue]
    need(
        sub["sourceStartMs"] <= at < sub["sourceEndMs"]
        and event["quote"] in sub["text"]
        and (
            story["kind"] == "original"
            or (
                matches(story["kind"], event["quote"])
                and evidence_matches(story["kind"], subs, cue)
            )
        ),
        "动作与对应原句、否定方向或时间不符，请复核",
    )
    phase = max(i for i, b in enumerate(beats) if b["first"] <= cue)
    need(
        beats[phase]["role"] in ("展开", "举例", "提醒", "收束")
        and (not phase or start >= subs[beats[phase]["first"]]["sourceStartMs"])
        and (
            phase + 1 == len(beats)
            or end <= subs[beats[phase + 1]["first"]]["sourceStartMs"]
        ),
        "情景不得跨阶段，开场、总览与互动保留实拍",
    )


def board(design, subs, duration):
    beats = design["direction"].get("beats", [])
    result = []
    for i, b in enumerate(beats):
        lo = b["first"]
        hi = beats[i + 1]["first"] if i + 1 < len(beats) else len(subs)
        start = subs[lo]["sourceStartMs"] if i else 0
        end = subs[hi]["sourceStartMs"] if hi < len(subs) else duration
        result.append(
            {
                **b,
                "endExclusive": hi,
                "startMs": start,
                "endMs": end,
                "actions": [
                    e["story"]["kind"]
                    for e in design["events"]
                    if "story" in e and lo <= e["story"]["cue"] < hi
                ],
            }
        )
    return result
