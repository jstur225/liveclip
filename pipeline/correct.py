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

# 第二轮：专挑第一轮漏掉的同音错字。实测纯文字指令无效（生育→声誉、公寓→公域
# 这类「识别成另一个常用词」的错字，模型在无示例时一律不改）；必须带 few-shot
# 示例 + 邻句上下文（ctx_before/ctx_after），模型才会动这种同音但都是合法词的错。
FEW_SHOT_EXAMPLES = """示例（同音字被识别成另一个常用词，必须改正）：
- 输入：{"i": 101, "text": "珍惜这个羽毛，珍惜这个生育", "ctx_before": ["我们特别珍惜羽毛"], "ctx_after": []}
  输出：{"i": 101, "text": "珍惜这个羽毛，珍惜这个声誉"}
  理由：与上文「羽毛」并列，生育→声誉
- 输入：{"i": 102, "text": "那公寓搜索的全部消失", "ctx_before": ["塔罗在整个互联网区"], "ctx_after": []}
  输出：{"i": 102, "text": "那公域搜索的全部消失"}
  理由：前文讲互联网平台，公寓→公域
- 输入：{"i": 103, "text": "就到工商跟税户去举报", "ctx_before": ["后来就给个学员"], "ctx_after": []}
  输出：{"i": 103, "text": "就到工商跟税务去举报"}
  理由：固定搭配工商税务，税户→税务"""


def _apply_one(u: dict, new_text: str) -> bool:
    """单句应用：1:1 字数校验通过则回写 words/text；返回是否应用。"""
    if not isinstance(new_text, str) or new_text == u["text"]:
        return False
    orig_content = [c for c in u["text"] if not is_punct(c)]
    new_content = [c for c in new_text if not is_punct(c)]
    if len(new_content) != len(orig_content):
        # 非标点字数不一致 → 放弃该句，保护时间戳
        return False
    # 应用：把纠正后的非标点字符映射回 words（与 token 时间戳一一对应）
    ci = 0
    for w in u["words"]:
        w["text"] = new_content[ci]
        ci += 1
    u["text"] = new_text
    return True


def _apply_batch(batch, corr, total_fixed: int) -> int:
    """把 DeepSeek 返回的 corrections 应用到批次；返回本轮修正数。"""
    for i, u in enumerate(batch):
        if i >= len(corr):
            continue
        if _apply_one(u, corr[i]):
            total_fixed += 1
    return total_fixed


def _ctx_payload(utterances: list, start: int, batch_size: int,
                 ctx_win: int = 2) -> list:
    """第二轮载荷：每句带前后各 ctx_win 句的邻句上下文（只读参考）。"""
    out = []
    n = len(utterances)
    for k in range(batch_size):
        i = start + k
        if i >= n:
            break
        out.append({
            "i": i,
            "text": utterances[i]["text"],
            "ctx_before": [utterances[j]["text"] for j in range(max(0, i - ctx_win), i)],
            "ctx_after": [utterances[j]["text"] for j in range(i + 1, min(n, i + ctx_win + 1))],
        })
    return out


# 第三轮：整段通读。把连续窗口按编号列出，模型通读上下文找错字
# （实测逐句/小批模式下 税户→税务、公寓→公域 会漏；整段模式能命中）。
PARAGRAPH_EXAMPLES = """转写里有同音/近音错字，例如：
- 「珍惜这个羽毛，珍惜这个生育」→ 生育是错字，应为「声誉」（与上文羽毛并列）；
- 「塔罗在整个互联网区，那公寓搜索的全部消失」→ 公寓是错字，应为「公域」（讲互联网平台）；
- 「就到工商跟税户去举报」→ 税户是错字，应为「税务」（固定搭配工商税务）。"""


def _paragraph_pass(utterances: list, window: int = 50, overlap: int = 10) -> int:
    """第三轮：整段通读纠错，返回本轮修正数。

    窗口连续窗口（50 句、步长 40），编号使用句子的全局下标；模型输出
    {"corrections": {"<i>": "纠正后文字"}}，只应用 1:1 字数校验通过的。
    """
    n = len(utterances)
    if n == 0:
        return 0
    fixed = 0
    stride = max(1, window - overlap)
    for start in range(0, n, stride):
        batch = utterances[start:start + window]
        numbered = "\n".join(f"{start + k}. {u['text']}" for k, u in enumerate(batch))
        user_prompt = f"""下面是一段中文直播口播转写，按句编号列出。转写里有同音/近音错字，例如：
{PARAGRAPH_EXAMPLES}

请通读整段，找出所有错字（结合前后句上下文，同音但语义不通就是错字），输出每句纠正后的文字。

规则：
- 每句只换错字，不增删任何非标点汉字（每句字数必须与原文一致）。
- 没有错的句子原样输出。
- 按原编号顺序全部输出，不要省略、不要解释。

只输出 JSON 对象：{{"corrections": {{"0": "...", "1": "..."}}}}
键为句号，值为纠正后文字。不要任何解释或代码围栏。

输入：
{numbered}"""
        print(f"      [第三轮（整段通读）] 处理第 {start + 1}–{start + len(batch)} / {n} 句…")
        try:
            data = chat_json("你是中文语音识别纠错专家。", user_prompt, temperature=0.0)
        except LLMError:
            print("      ⚠️ DeepSeek 返回无法解析，本窗放弃纠错（回退原文）")
            continue
        corr = data.get("corrections") or {} if isinstance(data, dict) else {}
        for k, u in enumerate(batch):
            new_text = corr.get(str(start + k))
            if isinstance(new_text, str) and _apply_one(u, new_text):
                fixed += 1
    return fixed


def correct_transcript(utterances: list, batch_size: int = 80) -> list:
    """DeepSeek 两轮逐批纠错，返回新 utterances（原列表被就地修改）。

    第一轮常规纠错（无上下文，修句子内部就能看出的错字）；
    第二轮带邻句上下文 + few-shot 示例，专挑漏网的「同音但都是常用词」错字
    （实测：无示例无上下文 → 0/21 修复；带示例带上下文 → 13/21）。
    两轮都受 1:1 字数约束保护，任何一轮字数不符都放弃该句回退原文。
    """
    total_fixed = 0
    total_checked = 0

    # 第一轮：普通逐句纠错
    round_fixed = 0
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
        print(f"      [第一轮] 处理第 {start + 1}–{start + len(batch)} / {len(utterances)} 句…")
        try:
            data = chat_json(SYSTEM_PROMPT, user_prompt, temperature=0.1)
        except LLMError:
            print("      ⚠️ DeepSeek 返回无法解析，本批放弃纠错（回退原文）")
            total_checked += len(batch)
            continue
        corr = data.get("corrections") or [] if isinstance(data, dict) else []
        round_fixed += _apply_batch(batch, corr, 0)
        total_checked += len(batch)
    total_fixed += round_fixed
    print(f"      [第一轮] 应用 {round_fixed} 处修正")

    # 第二轮：上下文 + few-shot 复查
    round_fixed = 0
    for start in range(0, len(utterances), batch_size):
        batch = utterances[start:start + batch_size]
        payload = _ctx_payload(utterances, start, batch_size)
        user_prompt = f"""下面是一段中文直播口播的逐句转写，已做过一轮同音字纠错，但仍有漏网错字。每项给出：
- i：句号（从 0 开始）
- text：待纠错句子
- ctx_before / ctx_after：该句的前后文（仅供参考，**不要修改上下文**）

{FEW_SHOT_EXAMPLES}

请对每项的 text 判断：
1. 先在心里列出每个可疑字/词及理由（结合 ctx_before/ctx_after 上下文；同音但语义不通就是错字，尤其注意「识别成了另一个常用词」的情况）。
2. 只改「确定是错字」的，输出纠正后的 text。

规则：
- 每句输出只含纠正后的句子本身，非标点汉字个数必须与输入 text 完全一致（只换字，不增删），否则字幕时间戳会错位。
- ctx_before / ctx_after 仅供参考，不修改、不输出。
- 按输入顺序一一对应输出，不要输出理由。
- 宁可多改，不要漏改；但不要改「本来就正确的句子」。

只输出 JSON 对象：{{"corrections": ["纠正后句0", "纠正后句1", ...]}}
corrections 长度必须等于输入条数，且顺序一一对应。不要任何解释或代码围栏。

输入：
{json.dumps(payload, ensure_ascii=False)}"""
        print(f"      [第二轮（上下文复查）] 处理第 {start + 1}–{start + len(batch)} / {len(utterances)} 句…")
        try:
            data = chat_json("你是中文语音识别纠错专家。", user_prompt, temperature=0.0)
        except LLMError:
            print("      ⚠️ DeepSeek 返回无法解析，本批放弃纠错（回退原文）")
            total_checked += len(batch)
            continue
        corr = data.get("corrections") or [] if isinstance(data, dict) else []
        round_fixed += _apply_batch(batch, corr, 0)
        total_checked += len(batch)
    total_fixed += round_fixed
    print(f"      [第二轮（上下文复查）] 应用 {round_fixed} 处修正")

    # 第三轮：整段通读（窗口 50 句、重叠 10）
    round_fixed = _paragraph_pass(utterances)
    total_fixed += round_fixed
    print(f"      [第三轮（整段通读）] 应用 {round_fixed} 处修正")

    print(f"      [纠错] 完成：检查 {total_checked} 句，三轮共应用 {total_fixed} 处修正")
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
