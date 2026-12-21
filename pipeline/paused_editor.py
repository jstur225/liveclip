"""Course review of frozen V3 drafts. No remote table or renderer access."""
from pathlib import Path

from . import course_editor as editor, formal_v2 as fv, review_draft as d, review_draft_duration as duration
from .core.job import job_dir, read_manifest
from .core.utils import read_json, write_json
from .isolated_agent import FAST_MODEL, IsolatedAgentError, fingerprint, run_task

SELECTION = "paused-editor-selection.json"

FORMAT = """sources以素材编号为键，每份原片按顺序列出[U编号,原话]。
候选为[全局编号,素材编号,实际保留的正文U编号列表,有效正文秒数,标题,账号,可选高光]。
正文只包含列出的U，其他句子仅供理解上下文，不可当作成片已有内容。只返回JSON对象
{"items":[[全局编号,是否保留,依据U,具体理由,替代编号]]}。每条恰好一次，保留用true或false。
依据U必须出自本条实际保留的正文U列表。理由用一句简短中文说明独有价值或缺失。
仅当被另一条保留稿替代时写该稿的全局编号，否则填null。"""
LEGACY_PROMPT = editor.LEGACY_PROMPT.split("sources以")[0] + FORMAT
PROMPT = editor.PROMPT.split("sources以")[0] + FORMAT
KNOWN_PROMPTS = {fingerprint(p): p for p in (LEGACY_PROMPT, PROMPT)}


def collect(batches):
    sources, candidates, refs, short, bindings = {}, [], [], [], {}
    seen = set()
    for sid, batch in enumerate(batches, 1):
        m = read_manifest(batch)
        state = fv.load_state(m)
        if (not state or state["phase"] not in {"duration", "ready", "uploaded"}
                or m["orchestration"]["state"] not in {"paused", "waiting_topic_review"}
                or editor.members(m) or m["orchestration"].get("workflowVersion") != "v3-fast"):
            raise IsolatedAgentError(f"{batch} 不符合旧批次暂停补审条件")
        if sid == 1:
            teacher = m["ipProfile"]["id"]
        root = job_dir(batch)
        rows = {r["recordId"]: r for r in read_json(root / "feishu-rows.json")["rows"]}
        entries = read_json(root / "review-draft-subtitle-plan.json")["items"]
        source = read_json(root / "semantic-source.json")["result"]["utterances"]
        lines = [[u, r["text"]] for u, r in enumerate(source)]
        sources[str(sid)] = lines
        if (teacher != m["ipProfile"]["id"] or seen.intersection(rows)
                or len(entries) != len(rows) or set(rows) != set(state["recordIds"])
                or {e["recordId"] for e in entries} != set(rows)):
            raise IsolatedAgentError("补审素材或字幕范围不匹配")
        seen.update(rows)
        bindings[batch] = binding(state)
        verified = {a["recordId"]: a for a in state.get("durationItems", [])}
        for e in sorted(entries, key=lambda x: int(x["index"])):
            rid = e["recordId"]
            if fingerprint({k: v for k, v in e.items() if k != "entryFingerprint"}) != e["entryFingerprint"]:
                raise IsolatedAgentError("正文清理记录发生变化")
            row = rows[rid]
            row["index"] = int(row["index"])
            kept = e["keptUtteranceIndexes"]
            for sentence in e["sentences"]:
                lines[sentence["utteranceIndex"]][1] = sentence["text"]
            plan = d.compile_plan(row, source, m, kept_utterance_indexes=kept,
                                  cleanup_fingerprint=e["entryFingerprint"])
            a = duration.assess(plan, source)
            if rid in verified and any(verified[rid][k] != a[k] for k in ("bodyDurationMs", "decision")):
                raise IsolatedAgentError("原时长回执与本地时间轴不符")
            ref = dict(batch=batch, file=Path(m["sourcePath"]).stem, recordId=rid, index=row["index"],
                       title=row["title"], bodyMs=a["bodyDurationMs"], entry=e["entryFingerprint"])
            if a["decision"] == "reject":
                short.append(ref)
                continue
            candidates.append([len(refs)+1, sid, kept, ref["bodyMs"]/1000, row["title"],
                               row["account"], row.get("highlightContent")])
            refs.append(dict(ref, start=min(kept), end=max(kept)))
    return dict(sources=sources, candidates=candidates), refs, short, bindings


def binding(state):
    return fingerprint({k: state[k] for k in ("batchId", "topicRound", "sourceIdentity",
                                             "reviewFingerprint", "recordIds", "cleanupTaskFingerprint")})


def run(batches, *, execute=run_task, save=True, prompt_fingerprint=None):
    material, refs, short, bindings = collect(batches)
    directory = job_dir(batches[0]) / "paused-editor"
    prompt = PROMPT if prompt_fingerprint is None else KNOWN_PROMPTS.get(prompt_fingerprint)
    if prompt is None:
        raise IsolatedAgentError("不支持的暂停补审提示词版本")
    request = fingerprint(dict(instructions=prompt, material=material))
    key = "course-editor-paused-" + fingerprint([request, refs, short, bindings])[:25]
    print("全课主编", len(refs), "条，正文不足60秒", len(short), "条", flush=True)
    receipt = execute(directory, key, prompt, material, max_input_bytes=editor.MAX_BYTES)
    if (not receipt.get("sessionId") or receipt.get("model") != FAST_MODEL
            or receipt.get("inputFingerprint") != request
            or receipt.get("executionPolicy") != "fresh-hermes-no-tools-v1"):
        raise IsolatedAgentError("主编收据不匹配")
    items = receipt["result"]["items"]
    decisions = editor.decode(items, refs)
    results = []
    for candidate, ref, verdict in zip(material["candidates"], refs, decisions):
        i, sid, kept = candidate[:3]
        evidence = verdict.get("evidenceIndexes", [verdict["evidence"]])
        if not set(evidence) <= set(kept):
            raise IsolatedAgentError(f"候选{i}引用已删除的正文")
        quotes = [material["sources"][str(sid)][u][1] for u in evidence]
        results.append(dict(ref, number=i, **verdict, quotes=quotes))
    report = dict(task=key, request=request, session=receipt["sessionId"], bindings=bindings,
                  results=results, short=short)
    if prompt == PROMPT:
        report["prompt"] = fingerprint(prompt)
    if save:
        write_json(directory / "review.json", report)
    print("全课保留", sum(r["keep"] for r in results), flush=True)
    return report


def confirmed(m, state):
    progress = fv.state_path(m).with_name("editor-progress.json")
    outputs = state.get("uploadedOutputs", [])
    if state["phase"] != "uploaded" and progress.exists():
        data = read_json(progress)
        if data["binding"]["state"] != state["fingerprint"] or data["batchId"] != m["batchId"]:
            raise d.ReviewDraftError("原有草稿回执不属于本轮")
        outputs = data["outputs"]
    return {x["recordId"]: x["fileToken"] for x in outputs if x.get("fileToken")}


def install(batches):
    """Pin the verified receipt beside each paused checkpoint. Do not resume or edit that checkpoint."""
    from .workflow import workflow_lock
    root = job_dir(batches[0]) / "paused-editor"
    report = read_json(root / "review.json")
    # Rebuild the exact request locally. A missing receipt must never trigger a new model call.
    def cached(directory, key, *args, **kwargs):
        return read_json(directory / "isolated-tasks" / (key + ".json"))
    if fingerprint(run(batches, execute=cached, save=False,
                       prompt_fingerprint=report.get("prompt", fingerprint(LEGACY_PROMPT)))) != fingerprint(report):
        raise d.ReviewDraftError("全课终选与原始回执不一致")
    for batch in batches:
        m = read_manifest(batch)
        if m["orchestration"]["state"] != "paused":
            continue
        with workflow_lock(batch, lock_name=fv.LOCK, recover_stale=False):
            m = read_manifest(batch)
            state = fv.load_state(m)
            if (m["orchestration"]["state"] != "paused" or state["phase"] not in {"duration", "ready"}
                    or report["bindings"][batch] != binding(state)):
                raise d.ReviewDraftError("当前已不在补审时的暂停断点")
            path = fv.state_path(m).with_name(SELECTION)
            gate = dict(anchor=batches[0], report=fingerprint(report), preserved=confirmed(m, state))
            if path.exists() and read_json(path) != gate:
                raise d.ReviewDraftError("已有不同的补审结果")
            write_json(path, gate)


def read_selection(m, state):
    path = fv.state_path(m).with_name(SELECTION)
    if not path.exists():
        return None
    gate = read_json(path)
    batch = m["batchId"]
    report = read_json(job_dir(gate["anchor"]) / "paused-editor" / "review.json")
    if fingerprint(report) != gate["report"] or report["bindings"][batch] != binding(state):
        raise d.ReviewDraftError("全课主编补审记录已变更")
    return gate, report


def scope(m, state):
    """Return allowed IDs in original order and old attachments that may only be reused."""
    review = read_selection(m, state)
    if not review:
        return None
    gate, report = review
    batch = m["batchId"]
    local = [r for r in report["results"] if r["batch"] == batch]
    passed = state.get("durationPassedRecordIds", state["passedRecordIds"])
    actual = {r["recordId"]: (r["entryFingerprint"], r["bodyDurationMs"])
              for r in state["durationItems"] if r["decision"] == "pass"}
    if ({r["recordId"]: (r["entry"], r["bodyMs"]) for r in local} != actual
            or set(passed) != set(actual) or not set(gate["preserved"]) <= set(passed)):
        raise d.ReviewDraftError("时长复检或正文与主编补审不符")
    chosen = {r["recordId"] for r in local if r["keep"]}
    return dict(ids=[r for r in passed if r in chosen or r in gate["preserved"]],
                selected=[r for r in passed if r in chosen], preserved=gate["preserved"], report=gate["report"])
