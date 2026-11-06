"""Opt-in real Hermes inference on synthetic transcript; never writes Feishu."""
from pathlib import Path
import argparse
import json
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipeline import config
from pipeline.core.job import create_job, job_dir, update_manifest
from pipeline.core.utils import write_json
from pipeline.ip_profiles import build_profile_snapshot
from pipeline.isolated_topics import POLICY, run as generate
from pipeline.topic_review import run as review


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True,
                        help="Explicitly enable model inference using the configured Hermes account")
    parser.parse_args()
    artifact = ROOT / "artifacts" / "isolated-smoke"
    artifact.mkdir(parents=True, exist_ok=True)
    fixture = artifact / "synthetic-transcript.txt"
    texts = [
        "如果你带的团队总是拖延，先别急着说员工不负责。你要看交代任务时有没有说清楚三件事。",
        "第一件事是结果。不要只说把客户跟进一下，要说今天六点前，确认客户是否参加明天的体验课。",
        "第二件事是负责人。一件事只能有一个最终负责的人，其他人可以协助，否则每个人都会以为别人会做。",
        "第三件事是验收。提前说清楚怎么判断完成，比如客户的明确答复要写进记录，不是发了消息就算完成。",
        "你可以检查一下最近一项没完成的任务，结果、负责人和验收，哪一项没说清楚就先补哪一项，再谈执行力。",
    ]
    fixture.write_text("\n".join(texts), encoding="utf-8")
    # A synthetic offline target makes accidental Feishu access impossible without
    # changing this script; do not import production .env into the dev worktree.
    config.FEISHU_TABLE_ID = "tbl_offline_smoke"
    config.FEISHU_CHEN_ANYI_TABLE_ID = "tbl_offline_smoke"
    profile = build_profile_snapshot("chen-anyi")
    manifest = create_job(str(fixture), ip_profile=profile)
    batch_id = manifest["batchId"]
    rows, start = [], 0
    for text, duration in zip(texts, (15000, 20000, 18000, 19000, 15000)):
        rows.append({"text": text, "start_time": start, "end_time": start + duration,
            "words": [{"text": char, "start_time": start + duration * i // len(text),
                       "end_time": start + duration * (i + 1) // len(text)} for i, char in enumerate(text)]})
        start += duration
    write_json(job_dir(batch_id) / "semantic-source.json", {"result": {"utterances": rows}})
    update_manifest(batch_id, stage="corrected", isolated_topics=dict(POLICY))
    generated = generate(batch_id)
    report = review(batch_id)
    print(json.dumps({"batchId": batch_id, "synthetic": True,
        "candidateCount": generated["candidateCount"], "reviewCounts": report["counts"],
        "reportFile": str(job_dir(batch_id) / "topic-review-report.json")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
