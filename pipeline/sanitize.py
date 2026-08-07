# -*- coding: utf-8 -*-
"""词义替换环节（sanitize）：平台高风险词替换，纠错之后、选题之前。

双通道：
  A 词表直替——config/highrisk_words.json 的 pairs（确定性，用户维护）；
  B AI 识别——DeepSeek 按 direction + 词表样例，识别词表外的高风险表达
    （词表不能完全包含，AI 通道是主路径之一，词表是它的方向种子）。

只改句内 text 与 words（保持原句时间戳范围，非标点字符均匀重分摊），
不动 start/end/U 区间 → 渲染与选题无感。
替换记录落 sanitize-report.json；审阅稿把替换词加粗标注，审稿可见。
"""
import json
import sys
from pathlib import Path

from .core.job import require_stage, advance_stage, job_dir
from .core.utils import read_json, write_json, is_punct
from .core.llm import chat_json, LLMError
from .config import ROOT, ensure_utf8_stdout

WORDLIST = ROOT / "config" / "highrisk_words.json"

SYSTEM_PROMPT = (
    "你是中文短视频内容安全编辑。你的任务：把高风险表达替换成安全、通顺、保留原意的说法。"
    "硬性要求：1) 只处理真正有风险的词/短语，宁缺毋滥，正常表述绝不改动；"
    "2) 替换词必须语义通顺、符合原句语境、与原话口吻一致；"
    "3) 你输出的 word 必须逐字出现在对应句的原文里；"
    "4) 输出 JSON：{\"replacements\": [{\"i\": 句号, \"word\": 原文词, \"to\": 替换词, \"reason\": 一句话原因}]}，"
    "没有要改的就输出 {\"replacements\": []}。"
)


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


def ai_pass(utterances: list, wordlist: dict, batch_size: int = 50) -> list:
    """通道 B：DeepSeek 按 direction + 词表样例识别词表外风险表达。"""
    direction = (wordlist.get("direction") or "").strip()
    samples = [p for p in wordlist.get("pairs", []) if (p.get("word") or "") != ""][:8]
    fixes = []
    total = len(utterances)
    for start in range(0, total, batch_size):
        batch = utterances[start:start + batch_size]
        payload = {
            "direction": direction,
            "dict_samples": samples,
            "sentences": [{"i": start + k, "text": u["text"]}
                          for k, u in enumerate(batch)],
        }
        try:
            resp = chat_json(SYSTEM_PROMPT,
                             json.dumps(payload, ensure_ascii=False),
                             temperature=0.1)
        except LLMError as ex:
            print(f"      ⚠️ 批次 {start}~{start + len(batch)} 调用失败跳过：{ex}")
            continue
        for f in resp.get("replacements") or []:
            try:
                i, word, to = int(f["i"]), str(f["word"]).strip(), str(f["to"]).strip()
            except (KeyError, TypeError, ValueError):
                continue
            if not (start <= i < start + len(batch)) or not word or not to:
                continue
            if _rewrite(utterances, i, word, to):
                fixes.append({"i": i, "word": word, "to": to,
                              "source": "ai", "reason": f.get("reason", "")})
        print(f"      [AI 通道] 批次 {start}~{start + len(batch)} 完成（累计替换 {len(fixes)} 处）")
    return fixes


def sanitize(batch_id: str) -> int:
    """读 source → 双通道替换 → 写 report + 覆写 source → stage=sanitized。"""
    require_stage(batch_id, "corrected")
    d = job_dir(batch_id)
    source = read_json(d / "semantic-source.json")
    utterances = source["result"]["utterances"]

    wordlist = {}
    if WORDLIST.exists():
        wordlist = read_json(WORDLIST)
    pairs = [p for p in wordlist.get("pairs", [])
             if (p.get("word") or "").strip() and (p.get("to") or "").strip()]

    print(f"[词义替换] {batch_id}：{len(utterances)} 句，词表 {len(pairs)} 条")
    fixes = dict_pass(utterances, pairs)
    print(f"  通道 A（词表直替）：{len(fixes)} 处")
    if pairs or (wordlist.get("direction") or "").strip():
        fixes += ai_pass(utterances, wordlist)
    else:
        print("  ⚠️ 词表为空且无 direction，跳过 AI 通道（去 config/highrisk_words.json 填写）")

    # 去重（同句同词多处来源只记一条，按应用顺序）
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
    ap = argparse.ArgumentParser(description="词义替换环节（词表直替 + AI 识别）")
    ap.add_argument("--job", required=True, help="batch-id")
    args = ap.parse_args()
    return sanitize(args.job)


if __name__ == "__main__":
    sys.exit(main())
