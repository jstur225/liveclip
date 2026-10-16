#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本地词义替换环节（sanitize）：仅词表直替，不调用外部 API。

用法：
  python -m pipeline.sanitize_local --job b20260807_141530_3f2a
"""
import json
import sys
from pathlib import Path

from .core.job import require_stage, advance_stage, job_dir
from .core.utils import read_json, write_json, is_punct
from .config import ROOT, ensure_utf8_stdout

WORDLIST = ROOT / "config" / "highrisk_words.json"


def _rewrite(utterances: list, i: int, old_word: str, new_word: str) -> bool:
    """整句替换：text 全替 + words 按原句时间戳范围重建（1:1 保持）。"""
    u = utterances[i]
    if not old_word or old_word == new_word or old_word not in u["text"]:
        return False
    u["text"] = u["text"].replace(old_word, new_word)
    content = [c for c in u["text"] if not is_punct(c)]
    start, end = u["start_time"], u["end_time"]
    n = len(content)
    if n:
        u["words"] = [
            {"text": ch,
             "start_time": int(round(start + (end - start) * k / n)),
             "end_time": int(round(start + (end - start) * (k + 1) / n))}
            for k, ch in enumerate(content)
        ]
    else:
        u["words"] = []
    return True


def dict_pass(utterances: list, pairs: list) -> list:
    """通道 A：词表逐词精确直替。返回替换记录。"""
    fixes = []
    for pair in pairs:
        word, to = (pair.get("word") or "").strip(), (pair.get("to") or "").strip()
        if not word or not to or word == to or len(word) < 2:
            continue
        for i in range(len(utterances)):
            if _rewrite(utterances, i, word, to):
                fixes.append({"i": i, "word": word, "to": to,
                              "source": "dict", "reason": "词表直替"})
    return fixes


def sanitize(batch_id: str) -> int:
    """读 source → 词表直替 → 写 report + 覆写 source → stage=sanitized。"""
    require_stage(batch_id, "corrected")
    d = job_dir(batch_id)
    source = read_json(d / "semantic-source.json")
    utterances = source["result"]["utterances"]

    wordlist = {}
    if WORDLIST.exists():
        wordlist = read_json(WORDLIST)
    pairs = [p for p in wordlist.get("pairs", [])
             if (p.get("word") or "").strip() and (p.get("to") or "").strip()]

    print(f"[本地词义替换] {batch_id}：{len(utterances)} 句，词表 {len(pairs)} 条")
    fixes = dict_pass(utterances, pairs)
    print(f"  词表直替：{len(fixes)} 处")

    # 去重
    seen, uniq = set(), []
    for f in fixes:
        key = (f["i"], f["word"], f["to"])
        if key not in seen:
            seen.add(key)
            uniq.append(f)
    fixes = uniq

    write_json(d / "sanitize-report.json", {"batchId": batch_id, "count": len(fixes),
                                             "items": fixes})
    write_json(d / "semantic-source.json", source)
    advance_stage(batch_id, "sanitized", artifacts={"sanitizeReport": "sanitize-report.json",
                                                     "sanitized": len(fixes)})
    print(f"[完成] 替换 {len(fixes)} 处 → sanitize-report.json，semantic-source.json 已覆写")
    return 0


def main() -> int:
    ensure_utf8_stdout()
    import argparse
    ap = argparse.ArgumentParser(description="本地词义替换环节（词表直替）")
    ap.add_argument("--job", required=True, help="batch-id")
    args = ap.parse_args()
    return sanitize(args.job)


if __name__ == "__main__":
    sys.exit(main())
