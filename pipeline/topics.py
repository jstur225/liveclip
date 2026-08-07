#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""选题环节：DeepSeek 从审阅稿挑高光片段 → semantic-plan.json（~20 条含 keywords）
+ feishu-rows.json（飞书选题审核台的行数据快照）。

keywords 契约：每个片段 2~6 个重点词/词组，必须逐字出现在该片段 U 区间原文中，
不含标点，用于渲染时的字幕重点词高亮。preflight 只保留原文逐字命中的词。

用法：
  python -m pipeline.topics --job b20260807_141530_3f2a [--intent "关注创业话题"] [--max-topics 20]
"""
import argparse
import json
import sys
from pathlib import Path

from .config import ensure_utf8_stdout
from .core.job import job_dir, require_stage, advance_stage
from .core.llm import chat_json, LLMError
from .core.utils import is_punct, ms_to_clock, write_json

SYSTEM_PROMPT = (
    "你是一个短视频切片专家，擅长从直播/口播录像的中文转写里挑出最适合做成短视频的高光片段。"
    "你会拿到一份带 U 编号的《语义审阅稿》，每行一句，U 编号是 0 基序号（U0000 = 第 0 句，"
    "U0001 = 第 1 句，依此类推）。你需要输出符合 newcut 语义计划契约的 JSON 数组。"
)


def build_user_prompt(review_text: str, intent: str, max_clips: int,
                      utterances_len: int) -> str:
    intent_line = f"用户重点关注：{intent}。" if intent else "挑选整体最精彩、最适合传播的内容。"
    return f"""下面是带 U 编号的直播转写审阅稿。{intent_line}

请挑出最多 {max_clips} 个高光片段，要求：
- 每个片段是一个「完整观点」：向前补齐必要背景，向后读到论证/案例/回扣完成，不要截断。
- 单片段时长建议 30 秒 ~ 3 分钟；相邻片段内容不要重复；题材/观点尽量多样，避免同质化。
- 优先选：强观点、干货、情绪高潮、互动爆点、金句、反转。

输出严格 JSON 数组，元素字段如下（除注明外均为必填）：
[
  {{
    "index": 1,
    "title": "短视频标题，中文 15 字以内",
    "titleLines": ["完整的话题行", "完整的结论行"],   // 正好两行，每行一句完整的话
    "coreViewpoint": "用一句话概括这个片段的核心观点",
    "startUtteranceIndex": 0,   // 审阅稿里的 U 编号数字本身（U0000 → 0）
    "endUtteranceIndex": 12,    // 含端点；必须 >= startUtteranceIndex
    "keywords": ["重点词1", "重点词2"],  // 2~6 个重点词/词组，必须逐字出现在该片段 U 区间原文中，不含标点，用于字幕高亮
    "hook": {{                  // 可选：选一句真实原话做开场钩子，其 U 编号必须落在 [start,end] 内
      "startUtteranceIndex": 5,
      "endUtteranceIndex": 6,
      "appeal": ["强判断"],       // 从 反常识/悬念/强情绪/强判断/明确利益/具体结果 中选
      "reason": "为什么这句最能抓住观众"
    }}
  }}
]

重要约束：
- startUtteranceIndex / endUtteranceIndex / hook 的 U 编号必须 >= 0 且 < {utterances_len}。
- hook 的起止 U 编号必须落在对应片段的 [startUtteranceIndex, endUtteranceIndex] 区间内。
- titleLines 必须是长度 1~2 的非空字符串数组。
- keywords 每个 2~12 字，不含标点；宁可少给，不要给出原文没有的词。
- 只输出 JSON，不要任何解释或代码围栏。

语义审阅稿：
{review_text}
"""


def _clean_keywords(raw, clip_text: str, clip_index: int) -> list:
    """清洗 keywords：限长/去重/只保留片段原文逐字命中的词。"""
    seen, out = set(), []
    for kw in raw or []:
        if not isinstance(kw, str):
            continue
        kw = kw.strip()
        if not kw or any(is_punct(ch) for ch in kw):
            continue
        if len(kw) > 12:
            kw = kw[:12]
        if kw in seen:
            continue
        if kw not in clip_text:  # 只保留原文逐字出现的词，保证高亮一定有效
            continue
        seen.add(kw)
        out.append(kw)
        if len(out) >= 8:
            break
    return out


def find_plan(review_text: str, intent: str, max_clips: int, utterances_len: int) -> list:
    data = chat_json(
        SYSTEM_PROMPT,
        build_user_prompt(review_text, intent, max_clips, utterances_len),
        temperature=0.3,
    )
    if isinstance(data, dict):
        data = data.get("plan", data.get("clips", data.get("highlights", [])))
    if not isinstance(data, list):
        raise SystemExit("DeepSeek 返回的不是数组，请检查输出。")
    return data


def preflight_plan(plan: list, utterances_len: int, clip_texts: list) -> list:
    """基础校验 + 规整（含 keywords 清洗），避免把明显错误丢给 newcut 才报错。"""
    if not plan:
        raise SystemExit("DeepSeek 未产出任何片段。")
    cleaned = []
    for i, item in enumerate(plan):
        try:
            idx = int(item.get("index", i + 1))
            s = int(item["startUtteranceIndex"])
            e = int(item["endUtteranceIndex"])
            title = str(item.get("title", "")).strip()
            title_lines = item.get("titleLines") or []
            assert s >= 0 and e >= s and e < utterances_len, "句段编号越界或倒置"
            assert title, "title 不能为空"
            assert isinstance(title_lines, list) and 1 <= len(title_lines) <= 2, "titleLines 需 1~2 行"
            assert all(str(t).strip() for t in title_lines), "titleLines 不能有空行"
            hook = item.get("hook")
            if hook:
                hs = int(hook["startUtteranceIndex"])
                he = int(hook["endUtteranceIndex"])
                assert s <= hs <= he <= e, "hook 必须落在正文 [start,end] 区间内"
            clip_text = clip_texts[i] if i < len(clip_texts) else ""
            keywords = _clean_keywords(item.get("keywords"), clip_text, idx)
            cleaned.append({
                "index": idx,
                "title": title,
                "titleLines": [str(t).strip() for t in title_lines],
                "coreViewpoint": str(item.get("coreViewpoint", "")).strip(),
                "keywords": keywords,
                "startUtteranceIndex": s,
                "endUtteranceIndex": e,
                "hook": (None if not hook else {
                    "startUtteranceIndex": int(hook["startUtteranceIndex"]),
                    "endUtteranceIndex": int(hook["endUtteranceIndex"]),
                    "appeal": hook.get("appeal") or [],
                    "reason": str(hook.get("reason", "")).strip(),
                }),
            })
        except (KeyError, ValueError, AssertionError, TypeError) as ex:
            print(f"      ⚠️ 跳过第 {i+1} 个片段（{ex}）：{json.dumps(item, ensure_ascii=False)[:120]}")
    if not cleaned:
        raise SystemExit("所有片段均未通过基础校验，已终止。")
    print(f"      DeepSeek 产出 {len(cleaned)} 个有效片段")
    return cleaned


def build_feishu_rows(plan: list, utterances: list) -> list:
    """plan → 飞书表格行数据（含时间轴/U 区间），recordId 由 feishu_sync push 时回填。"""
    rows = []
    for item in plan:
        s, e = item["startUtteranceIndex"], item["endUtteranceIndex"]
        u0, u1 = utterances[s], utterances[e]
        rows.append({
            "index": item["index"],
            "title": item["title"],
            "coreViewpoint": item.get("coreViewpoint", ""),
            "timeAxis": f"{ms_to_clock(u0['start_time'])} - {ms_to_clock(u1['end_time'])}",
            "uRange": f"U{str(s).zfill(4)} - U{str(e).zfill(4)}",
            "keywords": "、".join(item.get("keywords", [])),
            "status": "待选",
            "recordId": None,
        })
    return rows


def write_review_doc(plan: list, utterances: list, batch_id: str) -> None:
    """生成 选题审阅稿.md —— 文档式审核台（旧 highlights_summary.md 风格）。

    人工读这份文档（像读文章，不是表格列），在对话里回复「选 1,3,5…」即可。
    """
    lines = [f"# 选题审阅稿：{batch_id}", ""]
    if utterances:
        u0, u1 = utterances[0], utterances[-1]
        lines.append(f"范围：{ms_to_clock(u0['start_time'])} - {ms_to_clock(u1['end_time'])}（共 {len(utterances)} 句）")
    lines.append(f"候选 {len(plan)} 条（目标选 ≤15 条），回复格式：选 1,3,5,7…")
    for item in plan:
        s, e = item["startUtteranceIndex"], item["endUtteranceIndex"]
        u0, u1 = utterances[s], utterances[e]
        lines += [
            "",
            f"## {item['index']}. {item['title']}",
            f"- 时间段：{ms_to_clock(u0['start_time'])} - {ms_to_clock(u1['end_time'])}（U{str(s).zfill(4)} - U{str(e).zfill(4)}）",
        ]
        if item.get("coreViewpoint"):
            lines.append(f"- 核心观点：{item['coreViewpoint']}")
        kw = "、".join(item.get("keywords", []))
        if kw:
            lines.append(f"- 重点词：{kw}")
        hook = item.get("hook")
        if hook:
            if hook.get("appeal"):
                lines.append(f"- 钩子：{hook['appeal'][0]}")
            if hook.get("reason"):
                lines.append(f"- 理由：{hook['reason']}")
    (job_dir(batch_id) / "选题审阅稿.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ensure_utf8_stdout()
    ap = argparse.ArgumentParser(description="选题环节（DeepSeek 高光切片）")
    ap.add_argument("--job", required=True, help="batch-id")
    ap.add_argument("--intent", default="", help="重点关注的内容类型")
    ap.add_argument("--max-topics", type=int, default=20, help="最多出几个选题")
    args = ap.parse_args()

    require_stage(args.job, "corrected")
    d = job_dir(args.job)
    utterances = json.loads((d / "semantic-source.json").read_text(encoding="utf-8"))["result"]["utterances"]
    review_text = (d / "语义审阅稿.md").read_text(encoding="utf-8")
    utterances_len = len(utterances)
    print(f"[选题] {args.job}：{utterances_len} 句，调用 DeepSeek 生成 ≤{args.max_topics} 个选题…")

    plan_raw = find_plan(review_text, args.intent, args.max_topics, utterances_len)
    clip_texts = [
        "".join(u["text"] for u in utterances[p["startUtteranceIndex"]:p["endUtteranceIndex"] + 1])
        if isinstance(p, dict) and p.get("startUtteranceIndex") is not None else ""
        for p in plan_raw
    ]
    plan = preflight_plan(plan_raw, utterances_len, clip_texts)

    # 产出 <15 个有效片段时，放大范围重试一次
    if len(plan) < 15 and args.max_topics <= 20:
        print(f"      有效片段仅 {len(plan)} 个，放大到 {args.max_topics + 5} 重试一次…")
        plan_raw2 = find_plan(review_text, args.intent, args.max_topics + 5, utterances_len)
        clip_texts2 = [
            "".join(u["text"] for u in utterances[p["startUtteranceIndex"]:p["endUtteranceIndex"] + 1])
            if isinstance(p, dict) and p.get("startUtteranceIndex") is not None else ""
            for p in plan_raw2
        ]
        plan = preflight_plan(plan_raw2, utterances_len, clip_texts2)

    if not plan:
        raise SystemExit("DeepSeek 未产出任何通过校验的选题，已终止。")

    write_json(d / "semantic-plan.json", plan)
    rows = build_feishu_rows(plan, utterances)
    write_json(d / "feishu-rows.json", {"batchId": args.job, "rows": rows})
    write_review_doc(plan, utterances, args.job)
    advance_stage(args.job, "planned", artifacts={
        "plan": "semantic-plan.json",
        "feishuRows": "feishu-rows.json",
        "reviewDoc": "选题审阅稿.md",
        "topics": len(plan),
    })
    print(f"[完成] {len(plan)} 个选题 → semantic-plan.json / 选题审阅稿.md / feishu-rows.json")
    for item in plan:
        kw = "、".join(item["keywords"]) or "（无）"
        print(f"      {item['index']:>2} [{ms_to_clock(utterances[item['startUtteranceIndex']]['start_time'])}"
              f"-{ms_to_clock(utterances[item['endUtteranceIndex']]['end_time'])}] {item['title']} ｜ 重点词：{kw}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
