"""Opt-in real-source opening regression; never writes Feishu or changes any batch."""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipeline.clip_hooks import hook_rows
from pipeline.core.utils import read_json, write_json
from pipeline.isolated_agent import run_task
from pipeline.opening_search import select_hooks
from pipeline.topic_review import (OPENING_INSTRUCTIONS, INSTRUCTIONS, blind_material,
                                   validate_opening, validate_result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--topic", type=int, required=True)
    parser.add_argument("--trial", default="current")
    args = parser.parse_args()
    source = ROOT / "jobs" / args.batch
    utterances = read_json(source / "semantic-source.json")["result"]["utterances"]
    candidate = copy.deepcopy(next(c for c in read_json(source / "topic-candidates.json")["candidates"]
                                  if c["topicIndex"] == args.topic))
    # Only the former title is reused. Neither prior judgments nor creator
    # self-evaluations are sent to a blind reviewer.
    old = next(i for i in read_json(source / "topic-review-report.json")["items"]
               if i["topicIndex"] == args.topic)
    candidate["publishTitle"] = old["effectiveCandidate"]["publishTitle"]
    candidate["shortTitle"] = old["effectiveCandidate"]["shortTitle"]
    if not args.trial or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for c in args.trial):
        parser.error("trial只能使用小写字母、数字和-_ ")
    directory = ROOT / "artifacts" / "clip-opening-regression" / args.batch / f"D{args.topic}" / args.trial
    def call(task, prompt, material):
        print(task, flush=True)
        return run_task(directory, task, prompt, material, max_input_bytes=76000)
    variants = [{**candidate, "hook": None}]
    if candidate.get("hook"):
        variants.append(candidate)
    hooks, audit, sessions = select_hooks(candidate, utterances, call, prefix="reg-", budget=76000)
    variants.extend({**candidate, "hook": hook} for hook in hooks)
    results = []
    for number, value in enumerate(variants, 1):
        material = blind_material(value, utterances)
        opening_material = {key: material[key] for key in (
            "topicIndex", "account", "opening", "openingObservation", "title", "shortTitle")}
        receipt = call(f"reg-open-{number:02d}", OPENING_INSTRUCTIONS, opening_material)
        validate_opening(receipt["result"], opening_material)
        sessions.append(receipt["sessionId"])
        results.append({"hook": value.get("hook"), "assessment": receipt["result"]})
    rank = {"unknown": 0, "weak": 1, "medium": 2, "strong": 3}
    chosen = max(range(len(results)), key=lambda index: rank[results[index]["assessment"]["level"]])
    material = blind_material(variants[chosen], utterances)
    material["openingAssessment"] = results[chosen]["assessment"]
    full = call("reg-full", INSTRUCTIONS, material)
    sessions.append(full["sessionId"])
    result = copy.deepcopy(full["result"])
    result["dimensions"]["opening"] = material["openingAssessment"]
    if material["openingAssessment"]["level"] in {"weak", "unknown"}:
        for name in ("comments", "saves", "shares", "follows"):
            result["dimensions"][name] = {"level": "unknown", "reason": "入口尚无继续理由，不作互动正向预测", "evidence": []}
    verdict = validate_result(result, material, binary=True)
    if verdict == "repair":
        verdict = "reject"
    assert len(sessions) == len(set(sessions))
    hook = variants[chosen].get("hook")
    if hook:
        rows = hook_rows(hook, utterances)
        assert 0 < rows[-1]["endTime"]-rows[0]["startTime"] <= 5000
    report = {"sourceBatch": args.batch, "topicIndex": args.topic,
              "bodyRangeUnchanged": [candidate["startUtteranceIndex"], candidate["endUtteranceIndex"]],
              "search": audit, "options": results, "selected": chosen,
              "review": result, "decision": verdict, "sessionIds": sessions,
              "feishuWritten": False}
    write_json(directory / "report.json", report)
    print(json.dumps({"sourceBatch": args.batch, "topic": args.topic,
        "openingLevels": [r["assessment"]["level"] for r in results],
        "legalOptions": audit["legalOptionCount"], "selected": chosen, "decision": verdict,
        "bodyRangeUnchanged": report["bodyRangeUnchanged"], "report": str(directory / "report.json")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
