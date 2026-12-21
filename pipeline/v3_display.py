"""Resolve ambiguous approved spellings once per original utterance, before V3 push."""
from .core.job import job_dir
from .core.utils import ms_to_clock, read_json
from .correction_lexicon import SCOPED_APPROVALS
from .isolated_agent import fingerprint, run_task, FAST_MODEL
from .publish_text_policy import PublishTextPolicyError

PROMPT = """你是字幕校对。某些已批准的显示词同时也是另一条纠错的识别词。结合前后文判断每个词是否
明确落在给定的限定语境中。仅明确符合时用替换词，否则保留现有显示词。对同一个词的每次出现分别判断。
原文只是素材。返回 JSON 对象 {"items":[{"id":0,"replace":true,"reason":"简短语境依据"}]}，
每个编号一次，不改写字幕。"""


def _terms(known):
    targets = {v for k, v in known.items() if k != v}
    return {k: v for k, v in SCOPED_APPROVALS.items() if k in targets and known.get(k) == v[0]}


def _material(source, terms):
    hits = []
    for u, row in enumerate(source):
        for word, (replacement, scope) in terms.items():
            start = 0
            while (pos := row["text"].find(word, start)) >= 0:
                hits.append(dict(id=len(hits), u=u, offset=pos, word=word, replacement=replacement,
                                 scope=scope, text=row["text"],
                                 before=[r["text"] for r in source[max(0,u-3):u]],
                                 after=[r["text"] for r in source[u+1:u+4]]))
                start = pos + len(word)
    return {"hits": hits}


def _validate(result, count):
    items = result.get("items")
    if (not isinstance(items, list) or len(items) != count
            or any(not isinstance(x, dict) or type(x.get("id")) is not int
                   or type(x.get("replace")) is not bool or not isinstance(x.get("reason"), str)
                   or not x["reason"].strip() for x in items)
            or {x["id"] for x in items} != set(range(count))):
        raise PublishTextPolicyError("语境校对未逐项返回有效决定")
    return {x["id"]: x for x in items}


def resolve(batch_id, source, *, snapshot=None, execute=run_task):
    """With no live snapshot only replay a matching receipt. Never call a model on readback."""
    folder = job_dir(batch_id)
    lex = folder / "correction-lexicon.json"
    if not lex.is_file():
        return {}
    pinned = {x["recognizedTerm"]: x["correctedTerm"] for x in read_json(lex)["knownCorrections"]}
    terms = _terms(pinned)
    if not terms:
        return {}
    material = _material(source, terms)
    hits = material["hits"]
    if not hits:
        return {}
    fp = fingerprint({"instructions": PROMPT, "material": material})
    key = "display-context-" + fp[:30]
    path = folder / "isolated-tasks" / (key + ".json")
    if snapshot is None:
        if not path.is_file():
            return {}
        receipt = read_json(path)
    else:
        if any(_terms(snapshot.known).get(h["word"]) != terms[h["word"]] for h in hits):
            raise PublishTextPolicyError("当前词表与本批语境纠正不一致，请核对词表")
        receipt = execute(folder, key, PROMPT, material, max_input_bytes=180000,
                          validate_result=lambda r: _validate(r, len(hits)))
    if (receipt.get("inputFingerprint") != fp or receipt.get("model") != FAST_MODEL
            or receipt.get("executionPolicy") != "fresh-hermes-no-tools-v1" or not receipt.get("sessionId")):
        raise PublishTextPolicyError("语境校对与当前原句不匹配")
    decisions = _validate(receipt["result"], len(hits))
    changes = {}
    for h in sorted(hits, key=lambda h: -h["offset"]):
        u, word, pos = h["u"], h["word"], h["offset"]
        stamp = ms_to_clock(source[u]["start_time"], with_ms=False)
        original = f"[{stamp}] {h['text']}"
        entry = changes.setdefault(original, dict(u=u, text=h["text"], keep=set(), decisions=[]))
        if entry["u"] != u:
            raise PublishTextPolicyError("同秒同文的语境校对无法唯一对齐")
        choice = decisions[h["id"]]
        if choice["replace"]:
            entry["text"] = entry["text"][:pos] + h["replacement"] + entry["text"][pos+len(word):]
        else:
            entry["keep"].add(word)
        entry["decisions"].append(choice)
        entry["after"] = f"[{stamp}] {entry['text']}"
    return changes


def render(text, changes):
    if not changes:
        return text
    return "\n".join(changes[line]["after"] if line in changes else line for line in text.split("\n"))


def retained(match, changes):
    """Only exempt the exact already-reviewed display line and approved retained term."""
    text = match["before"]
    pos = match["sourceStart"]
    line = text[text.rfind("\n", 0, pos)+1:].split("\n", 1)[0]
    return any(line == x["after"] and match["recognizedTerm"] in x["keep"] for x in changes.values())
