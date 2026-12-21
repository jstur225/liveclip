"""V3 title-only repairs before Feishu publication. Never edit an approved body."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unicodedata

from . import draft_editor, review_draft as draft
from .core.utils import read_json, write_json
from .publish_text_policy import active_replacements, rewrite_generated_text
from .title_layout import _video_geometry
from .title_policy import title_disabled

GUIDE = """
本次主标题、视频号短标题要让没看过正文的人一眼读懂。正文与原话证据中的拼音替代词照录，
两个标题都必须避开这些替代写法和会被转成拼音的原词。不能改用谐音、拆字或把拼音还原回敏感原词。
从正文找具体人物、动作、选择、反差或结果，换成自然中文讲同一个问题，不得编造或转移主题。
正常英文缩写、品牌可保留。主标题含标点最多20字，短标题最多8字，短标题须能独立用作单行标题。
在同一个proposal中给出lines和highlightPhrase。横屏一行，竖屏去掉标点空白后8字以内一行，
超过8字分两行。逐字拼回主标题，按语义断开，两行视觉长度尽量接近，不要让短引子独占一行。
标黄词完整落在其中一行。"""


def substitutions(snapshot):
    """Only Latin replacement tokens from the course dictionary, not arbitrary English."""
    if snapshot is None:
        return set()
    pairs = {**active_replacements(snapshot), **snapshot.scoped}
    return {word.casefold() for source, target in pairs.items()
            for word in re.findall(r"[A-Za-z]+", target)
            if len(word) >= 2 and not word.isupper() and word not in source}


def hits(text, words):
    text = unicodedata.normalize("NFKC", text).casefold()
    return sorted(set(re.findall(r"[a-z]+", text)) & words)


def check_words(proposal, snapshot, words):
    from .title_agent import TitleProposalError
    problems = []
    for key, label, limit in (("title", "主标题", 20), ("shortTitle", "短标题", 8)):
        raw = str(proposal.get(key) or "").strip()
        final = rewrite_generated_text(raw, snapshot)[0] if snapshot is not None else raw
        found = hits(raw + " " + final, words)
        if found:
            problems.append(f"{label}「{raw}」发布后含拼音替代词 {', '.join(found)}")
        if len(final) > limit:
            problems.append(f"{label}发布后共{len(final)}字，超过{limit}字")
        if raw and title_disabled(final):
            problems.append(f"{label}不能使用关闭标题标记")
    if problems:
        raise TitleProposalError("。".join(problems))


def preflight(manifest, candidate, source, title, proposed, geometry):
    """Use the production renderer's plan-only mode. No media encoding or uploads."""
    from .title_agent import TitleProposalError
    lines, phrase = draft_editor.title_layout(title, proposed, geometry["maxTitleLines"])
    a, b = candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]
    # A title revision can use only the kept sentences, with clip-local indexes.
    # Subtitle-only revisions supply real sentence spans but no per-word times.
    # For this temporary ASS probe only, treat such a sentence as a single span.
    speech = [row if row.get("words") else dict(row, words=[row]) for row in source[a:b+1]]
    subtitles = [dict(utteranceIndex=i, sourceStartMs=row["start_time"],
                      sourceEndMs=row["end_time"], text=row["text"]) for i, row in enumerate(speech)]
    plan = dict(index=candidate["topicIndex"], title=title, titleLines=lines,
                titleHighlightPhrase=phrase, account=candidate["account"], keywords=[],
                startUtteranceIndex=0, endUtteranceIndex=len(speech)-1, strictHumanBoundaries=True,
                cleanup={"enabled": False}, transition={"durationMs": 0},
                reviewDraft={"resolution": "720p", "humanSubtitlesApproved": False},
                draftSubtitles=subtitles, subtitles={"fontSize": 85, "maxLines": 1, "maxCharsPerLine": 13})
    with tempfile.TemporaryDirectory(prefix="v3-title-") as folder:
        root = Path(folder)
        write_json(root / "plan.json", [plan])
        write_json(root / "speech.json", {"result": {"utterances": speech}})
        cmd = [str(draft.NODE_EXE), str(draft.ROOT / "scripts/newcut.mjs"), "render",
               "--video", manifest["sourcePath"], "--transcript",
               str(root / "speech.json"),
               "--plan", str(root / "plan.json"), "--output", folder,
               "--review-draft", "720p", "--plan-only", "true"]
        env = {**os.environ, "FFPROBE_BIN": str(draft.FFPROBE_BIN),
               "FFMPEG_BIN": str(draft.FFPROBE_BIN.with_name("ffmpeg.exe"))}
        res = subprocess.run(cmd, cwd=draft.ROOT, env=env, capture_output=True,
                             encoding="utf-8", errors="replace", timeout=90)
        if res.returncode:
            error = res.stderr.strip()[-600:]
            if re.search(r"切片 \d+ (?:标题|至少一行标题|缺少可还原飞书标题|无法测量标题行)", error):
                raise TitleProposalError(f"分行{lines}试排未通过。{error}")
            raise draft.ReviewDraftError(f"标题试排环境或素材异常：{error}")
        item = read_json(root / "edit-plans.json")[0]
        layout = item["titleLayout"]
        return {"lines": lines, "highlightPhrase": phrase,
                "measuredWidths": [x["measuredWidth"] for x in layout["lines"]],
                "targetWidth": layout["targetWidth"], "tolerancePx": layout["tolerancePx"]}


def prepare(manifest, candidate, source, call, task, prompt, material, payload_base, snapshot):
    from .title_agent import TitleProposalError, TitleReviewOutputError, validate_title_payload
    words = substitutions(snapshot)
    prompt += GUIDE
    context = "\n".join([material["takeaway"], *(r["text"] for r in material["body"])])
    mapped = {k: v for k, v in active_replacements(snapshot).items()
              if (k in context or v in context) and hits(v, words)} if snapshot else {}
    geometry = _video_geometry(manifest)
    material = {**material, "avoidReplacements": sorted(words), "avoidTitleTerms": mapped,
                "orientation": geometry["orientation"]}
    sessions, failures, drafts = [], [], []

    def validate(raw, session):
        check_words(raw, snapshot, words)
        payload = {**payload_base, "proposals": [raw]}
        title, = validate_title_payload(payload, [candidate], source, batch_id=manifest["batchId"],
            source_fp=payload_base["sourceFingerprint"], formula_fp=payload_base["formulaLibraryFingerprint"],
            publish_lexicon=snapshot, require_method_plan=True)
        if title["title"] in material["reservedTitles"]:
            raise TitleProposalError("主标题与已保留标题重复")
        layout = preflight(manifest, candidate, source, title["title"], raw, geometry)
        original = {k: v for k, v in candidate.items() if k not in ("draftTitleOnly", "titleFromShort")}
        return {**original, "publishTitle": title["title"], "shortTitle": title["shortTitle"],
                "draftLayout": layout, "titleAudit": title, "titleSessionId": session,
                "titleDraft": {k: raw[k] for k in ("title", "shortTitle")},
                "titleAdjustments": list(failures)}

    for attempt, suffix in enumerate(("", "-rewrite", "-compact")):
        instruction = prompt
        if attempt:
            instruction += ("\n只修这一条，依据 validationError 和 previousResult 重写。保持原话证据、正文范围和事实。"
                            "只短标题有问题就保留主标题。排版问题可先调整分行，仍不合适就换一种完整表达。"
                            "不要原样照抄失败的标题和分行组合。")
        if attempt == 2:
            instruction += "\n请改用5到8个汉字的独立自然单行主标题，短标题可以与其相同。"
        receipt = call(task + suffix, instruction, material)
        sessions.append(receipt["sessionId"])
        proposals = receipt["result"].get("proposals")
        try:
            if not isinstance(proposals, list) or len(proposals) != 1 or not isinstance(proposals[0], dict):
                raise TitleProposalError("必须只返回一组完整的标题提案")
            raw = proposals[0]
            drafts.append((raw, receipt["sessionId"]))
            return validate(raw, receipt["sessionId"]), sessions
        except TitleProposalError as exc:
            failures.append(str(exc))
            material = {**material, "validationError": str(exc), "previousResult": receipt["result"]}
    # Use an independently readable AI short title only after the full rewrites fail.
    for raw, session in reversed(drafts):
        short = str(raw.get("shortTitle") or "").strip()
        if not short or short == raw.get("title"):
            continue
        try:
            result = validate(dict(raw, title=short, lines=[short]), session)
        except TitleProposalError:
            continue
        return {**result, "titleFromShort": True}, sessions

    # Keep a review copy deliverable even if both titles fail. Use the topic
    # writer's labels, mark it for retitling, and still require genuine evidence.
    tags = candidate.get("aiTags") or []
    labels = ["·".join(tags)] if len(tags) == 2 else []
    labels.append(f"课堂选段{candidate['topicIndex']:03d}")
    for label in labels:
        for raw, session in reversed(drafts):
            try:
                result = validate(dict(raw, title=label, shortTitle=label.replace("·", ""),
                                       lines=[label], highlightPhrase=label[:2]), session)
            except TitleProposalError:
                continue
            return {**result, "draftTitleOnly": True}, sessions
    raise TitleReviewOutputError(failures[-1], sessions)
