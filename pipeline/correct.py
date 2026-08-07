#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""纠错环节：DeepSeek 按上下文修正同音/近音识别错别字。

约束（不可破坏）：只替换「错的汉字」，不增删任何非标点汉字——词级时间戳按
非标点字符一一对齐，字数变化即字幕时间错位。字数不符的句子放弃纠错回退原文。

用法：
  python -m pipeline.correct --job b20260807_141530_3f2a
"""
import argparse
import json
import sys
import time
from pathlib import Path

from .config import ensure_utf8_stdout
from .core.job import job_dir, require_stage, advance_stage, read_manifest
from .core.llm import chat_json, LLMError
from .core.utils import is_punct, write_json

SYSTEM_PROMPT = (
    "你是中文语音识别纠错专家，负责修正口语化中文直播转写里的识别错误。"
    "常见错误类型：同音字、近音字、方言音误识，以及把专有名词/影视名/英文术语识别错。"
    "务必逐句、逐字检查，把明显识别错的字恢复正确用字——尤其是：\n"
    "1) 影视/书名/品牌/人名/地名（例如『大话西游』常被误识为『大话之购』、『像模像样』"
    "误识为『雪沃正儿八经』）；\n"
    "2) 英文缩写与术语（例如『PTSD』常被误识为『PDSD』）；\n"
    "3) 任何让句子读起来不通顺、不合语境的错字。\n"
    "不要因为句子多就跳过明显错误；宁可多修可信的，也不要留下明显错字。"
)


def correct_transcript(utterances: list, batch_size: int = 80) -> list:
    """DeepSeek 逐批纠错，返回新 utterances（原列表被就地修改）。"""
    total_fixed = 0
    total_checked = 0
    for start in range(0, len(utterances), batch_size):
        batch = utterances[start:start + batch_size]
        payload = [u["text"] for u in batch]
        user_prompt = f"""下面是一段中文直播口播的逐句转写（JSON 字符串数组，下标即从 0 开始的句序）。请逐句纠正其中的同音字 / 近音字 / 方言音识别错误，恢复正确用字。

纠正规则（非常重要）：
1. 只修正「明显识别错的字」，不要改写、不要润色、不要增删任何「非标点汉字」。
2. 每个句子的「非标点汉字个数」必须与原文完全一致（只换错字，不增删），否则字幕时间戳会错位。
3. 标点可酌情修正或补全，但不强制。
4. 专有名词（人名、品牌、影视、地名、术语）尤其要纠正准确。
5. 拿不准的句子保持原样。

只输出 JSON 对象，形如：{{"corrections": ["纠正后句0", "纠正后句1", ...]}}
corrections 数组长度必须等于输入数组长度，且顺序一一对应。不要任何解释或代码围栏。

输入转写：
{json.dumps(payload, ensure_ascii=False)}"""
        print(f"      [纠错] 处理第 {start + 1}–{start + len(batch)} / {len(utterances)} 句…")
        try:
            data = chat_json(SYSTEM_PROMPT, user_prompt, temperature=0.1)
        except LLMError:
            # 单批解析失败不中断：该批放弃纠错（保护时间戳安全）
            print("      ⚠️ DeepSeek 返回无法解析，本批放弃纠错（回退原文）")
            total_checked += len(batch)
            continue
        corr = data.get("corrections") or [] if isinstance(data, dict) else []
        for i, u in enumerate(batch):
            if i >= len(corr):
                continue
            new_text = corr[i]
            if not isinstance(new_text, str) or new_text == u["text"]:
                continue
            orig_content = [c for c in u["text"] if not is_punct(c)]
            new_content = [c for c in new_text if not is_punct(c)]
            if len(new_content) != len(orig_content):
                # 非标点字数不一致 → 放弃该句，保护时间戳
                continue
            # 应用：把纠正后的非标点字符映射回 words（与 token 时间戳一一对应）
            ci = 0
            for w in u["words"]:
                w["text"] = new_content[ci]
                ci += 1
            u["text"] = new_text
            total_fixed += 1
        total_checked += len(batch)

    print(f"      [纠错] 完成：检查 {total_checked} 句，应用 {total_fixed} 处修正")
    return utterances


def main() -> int:
    ensure_utf8_stdout()
    ap = argparse.ArgumentParser(description="纠错环节（DeepSeek 同音纠错）")
    ap.add_argument("--job", required=True, help="batch-id")
    args = ap.parse_args()

    require_stage(args.job, "transcribed")
    d = job_dir(args.job)
    source_path = d / "semantic-source.json"
    utterances = json.loads(source_path.read_text(encoding="utf-8"))["result"]["utterances"]
    print(f"[纠错] {args.job}：{len(utterances)} 句，调用 DeepSeek…")

    correct_transcript(utterances)

    src = {"result": {"utterances": utterances},
           "correctedAt": time.strftime("%Y-%m-%d %H:%M:%S")}
    write_json(source_path, src)

    from .transcribe import write_review_md
    dur_ms = max((u["end_time"] for u in utterances), default=0)
    video_name = Path(read_manifest(args.job)["sourcePath"]).name
    write_review_md(utterances, video_name, dur_ms, str(d / "语义审阅稿.md"))
    advance_stage(args.job, "corrected")
    print(f"[完成] {args.job} 纠错后语义源与审阅稿已回写")
    return 0


if __name__ == "__main__":
    sys.exit(main())
