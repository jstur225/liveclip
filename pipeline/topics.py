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
import re
import sys
from pathlib import Path

from .config import ensure_utf8_stdout
from .core.job import job_dir, require_stage, advance_stage
from .core.llm import chat_json, LLMError
from .core.utils import is_punct, ms_to_clock, read_json, write_json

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
- 单片段时长至少 1 分钟（60 秒以上），最长 3 分钟；相邻片段内容不要重复；题材/观点尽量多样，避免同质化。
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
        if "index" in data and "title" in data:  # 模型直接返回了单个片段对象
            data = [data]
        else:
            data = data.get("plan", data.get("clips", data.get("highlights", [])))
    if not isinstance(data, list):
        raise SystemExit("DeepSeek 返回的不是数组，请检查输出。")
    return data


def preflight_plan(plan: list, utterances_len: int, clip_texts: list,
                   utterances: list = None, min_duration_s: float = 60.0) -> list:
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
            if utterances:
                dur = (utterances[e]["end_time"] - utterances[s]["start_time"]) / 1000
                assert dur >= min_duration_s, f"时长 {dur:.0f}s < {min_duration_s:.0f}s"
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


def _episode_tag(source_path: str) -> str:
    """源文件名 (2)/(3) → 上集/下集/第N集；无则「正片」。"""
    m = re.search(r"\((\d+)\)", Path(source_path).name)
    if not m:
        return "正片"
    n = int(m.group(1))
    return "上集" if n == 1 else "下集" if n == 2 else f"第{n}集"


def _clock_sec(ms: float) -> str:
    return ms_to_clock(ms, with_ms=False)  # HH:MM:SS


def _fmt_range(u0: dict, u1: dict) -> str:
    """[00:43:34–46:13]：同一小时内结束省略小时。"""
    s, e = _clock_sec(u0["start_time"]), _clock_sec(u1["end_time"])
    if s[:2] == e[:2] == "00":
        return f"[{s[3:]}–{e[3:]}]"
    return f"[{s}–{e}]"


def _duration_minutes(u0: dict, u1: dict) -> str:
    sec = (u1["end_time"] - u0["start_time"]) / 1000
    m = int(sec // 60)
    return f"{m} 分钟" if m >= 1 else f"{int(round(sec))} 秒"


def _est_words(text: str) -> str:
    wc = sum(1 for c in text if not is_punct(c))
    return f"~{max(100, round(wc / 100) * 100)} 字"


def _source_line(episode: str, u0: dict, u1: dict, text: str) -> str:
    return f"来源：{episode} {_fmt_range(u0, u1)}｜{_duration_minutes(u0, u1)} / {_est_words(text)}"


def _composed_title(item: dict) -> str:
    tl = item.get("titleLines") or []
    if len(tl) >= 2:
        return f"{tl[0]}：{tl[1]}"
    return str(item.get("title", ""))


def _content_lines(utterances: list, s: int, e: int) -> list:
    return [f"[{_clock_sec(u['start_time'])}] {u['text']}" for u in utterances[s:e + 1]]


def build_feishu_rows(plan: list, utterances: list, source_path: str) -> list:
    """plan → 飞书表格行数据，recordId 由 push 回填。

    定稿格式（2026-08-07 固定）：标题 D{n}｜主标题：结论；来源 集数+范围+时长+字数；
    核心观点一句话；内容 = 逐句带时间戳的字幕全文；重点词 = 语义 keywords 顿号连接。
    """
    episode = _episode_tag(source_path)
    rows = []
    for item in plan:
        s, e = item["startUtteranceIndex"], item["endUtteranceIndex"]
        u0, u1 = utterances[s], utterances[e]
        text = "".join(u["text"] for u in utterances[s:e + 1])
        rows.append({
            "index": item["index"],
            "title": f"D{item['index']}｜{_composed_title(item)}",
            "source": _source_line(episode, u0, u1, text).removeprefix("来源："),
            "coreViewpoint": item.get("coreViewpoint", ""),
            "content": "\n".join(_content_lines(utterances, s, e)),
            "uRange": f"U{str(s).zfill(4)} - U{str(e).zfill(4)}",
            "keywordsText": "、".join(item.get("keywords") or []),
            "status": "待选",
            "recordId": None,
        })
    return rows


def _sanitize_map(batch_id: str) -> dict:
    """sanitize-report.json → {句i: [替换词 to]}（审阅稿标注替换点用）。"""
    p = job_dir(batch_id) / "sanitize-report.json"
    if not p.exists():
        return {}
    try:
        items = read_json(p).get("items", [])
    except Exception:
        return {}
    smap = {}
    for f in items:
        smap.setdefault(f["i"], []).append(f["to"])
    return smap


def build_review_lines(plan: list, utterances: list, batch_id: str) -> list:
    """审阅稿内容行（用户定稿格式），md 与飞书文档共用。

    每条：D{n}｜主标题：结论 ／ 来源行（集数 范围｜时长 / 字数）／ 逐句时间戳内容全文。
    词义替换过的词（sanitize-report）以 **加粗** 标注，审稿可见。
    """
    smap = _sanitize_map(batch_id)
    manifest = read_json(job_dir(batch_id) / "manifest.json")
    episode = _episode_tag(manifest.get("sourcePath", ""))
    lines = [f"# 选题审阅稿：{batch_id}"]
    if utterances:
        u0, u1 = utterances[0], utterances[-1]
        lines.append(f"范围：{_clock_sec(u0['start_time'])} - {_clock_sec(u1['end_time'])}（共 {len(utterances)} 句）")
    lines.append(f"候选 {len(plan)} 条（建议选 ≤15 条），回复格式：选 1,3,5,7…")
    for item in plan:
        s, e = item["startUtteranceIndex"], item["endUtteranceIndex"]
        u0, u1 = utterances[s], utterances[e]
        text = "".join(u["text"] for u in utterances[s:e + 1])
        content_lines = []
        for k, ln in enumerate(_content_lines(utterances, s, e)):
            for m in smap.get(s + k, []):  # 替换词加粗（时间戳段不含词，安全）
                ln = ln.replace(m, f"**{m}**")
            content_lines.append(ln)
        lines += [
            "",
            f"## D{item['index']}｜{_composed_title(item)}",
            _source_line(episode, u0, u1, text),
            *["    " + ln for ln in content_lines],
        ]
    return lines


def write_review_doc(plan: list, utterances: list, batch_id: str) -> None:
    """本地 选题审阅稿.md（内部存档用；审核台在飞书文档）。"""
    lines = build_review_lines(plan, utterances, batch_id)
    (job_dir(batch_id) / "选题审阅稿.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _highlight_segments(text: str, keywords: list) -> list:
    """text → [(段, 是否重点词)]：贪心最长优先、不重叠的逐字命中切分。

    命中段按语义计划里该片段的 keywords 找（已由 preflight 保证逐字出现），
    用于飞书文档内联高亮；没命中的整行原样返回。
    """
    kws = sorted((k for k in keywords if isinstance(k, str) and k and k in text),
                 key=len, reverse=True)
    spans = []  # (start, end)
    for kw in kws:
        start = 0
        while True:
            i = text.find(kw, start)
            if i < 0:
                break
            if all(not (s < i + len(kw) and i < e) for s, e in spans):
                spans.append((i, i + len(kw)))
            start = i + 1
    spans.sort()
    segs, pos = [], 0
    for s, e in spans:
        if s > pos:
            segs.append((text[pos:s], False))
        segs.append((text[s:e], True))
        pos = e
    if pos < len(text):
        segs.append((text[pos:], False))
    return segs


# 高亮样式：背景色高亮（数字枚举码，3=黄色，用户实测确认；见 docs/archive/feishu-docx-notes）
_HL_STYLE = {"background_color": 3}

# 连续中文串（高频词挖掘的切分单元）
_CJK = re.compile(r'[一-鿿]+')

try:
    import jieba  # 高频词切分（venv 已装）；失败时回退 _CJK 逐字
    _TOKENIZER = "jieba"
except ImportError:  # pragma: no cover
    jieba = None
    _TOKENIZER = "raw"

# 高频词挖掘的停用词（口播高频填充词/虚词，不作为重点词高亮）
_STOP_WORDS = frozenset((
    "就是", "然后", "因为", "所以", "但是", "觉得", "知道", "没有", "真的",
    "自己", "我们", "你们", "他们", "她们", "一个", "不是", "什么", "怎么",
    "这个", "那个", "现在", "时候", "如果", "需要", "可以", "应该", "已经",
    "这样", "那样", "其实", "虽然", "而且", "或者", "可能", "东西", "事情",
    "问题", "大家", "朋友", "老师", "同学", "一点", "很多", "有些",
    "这些", "那些", "里面", "上面", "外面", "今天", "昨天", "明天", "最近",
    "特别", "非常", "一直", "直接", "完全", "基本", "肯定", "一定",
    "意思", "感觉", "想法", "回到", "起来", "过来", "出去", "进去",
    "这里", "那里", "这么", "那么", "下来", "上去", "出来", "后来",
    "之后", "以后", "之前", "同时", "还有", "另外", "比较", "不过",
    "不管", "只要", "只有", "只是", "于是", "接着", "反正", "那种",
    "这种", "比如说", "一些", "就是", "所以", "然后",
))


def _clip_word_freq(utterances: list, s: int, e: int) -> dict:
    """片段内实词频次表 {词: (总次数, 出现行数)}：jieba 分词，2 字以上、非停用词。

    只统计该片段 U 区间原文，保证返回的每个词一定逐字出现在原句里。
    """
    from collections import Counter, defaultdict

    cnt, line_of = Counter(), defaultdict(set)
    for i in range(s, e + 1):
        text = utterances[i]["text"]
        words = jieba.lcut(text) if jieba else _CJK.findall(text)
        for w in words:
            w = w.strip()
            if len(w) >= 2 and w not in _STOP_WORDS and len(set(w)) > 1:
                cnt[w] += 1
                line_of[w].add(i)
    return {w: (cnt[w], len(line_of[w])) for w in cnt}


def _line_highlights(text: str, freq: dict, plan_keywords: list,
                     min_freq: int = 3, min_lines: int = 2,
                     fallback: int = 2) -> list:
    """该行的高亮词：语义 plan keywords 命中 + 行内片段高频实词；都没有时兜底选本行实词。

    - 高频层：该词在片段内 ≥min_freq 次且出现在 ≥min_lines 行（片段主题词）
    - 兜底层：本行没有任何命中词时，按（片段频次, 词长）取最有内容的 fallback 个词，
      保证基本每句都有重点词；纯虚词句（就/嗯/然后呢）自然不高亮
    逐字匹配由调用方 `_highlight_segments` 完成（贪心最长优先、不重叠）。
    """
    tokens = [raw.strip() for raw in (jieba.lcut(text) if jieba else _CJK.findall(text))]
    hits = [k for k in plan_keywords if isinstance(k, str) and k and k in text]
    for w in tokens:
        c, nline = freq.get(w, (0, 0))
        if (len(w) >= 2 and w not in _STOP_WORDS and len(set(w)) > 1
                and c >= min_freq and nline >= min_lines):
            hits.append(w)
    if not hits and fallback > 0:
        cands = [w for w in tokens if len(w) >= 2 and w not in _STOP_WORDS and len(set(w)) > 1]
        cands.sort(key=lambda w: (freq.get(w, (0, 0))[0], len(w)), reverse=True)
        hits = cands[:fallback]
    seen, out = set(), []
    for w in hits:
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


_MARK_STYLE = {"bold": True, "underline": True}


def _mark_segments(segs: list, marks: list) -> list:
    """(content, hl) 段 → (content, hl, mark) 段：把替换词拆出并标记（贪心第一命中）。

    标记段 = 词义替换点（审稿可见，区别于重点词黄色高亮）。
    """
    out = []
    for content, hl in segs:
        if hl or not marks:
            out.append((content, hl, False))
            continue
        cur = content
        while cur:
            best = None
            for m in marks:
                pos = cur.find(m)
                if pos >= 0 and (best is None or pos < best[0]
                                 or (pos == best[0] and len(m) > len(best[1]))):
                    best = (pos, m)
            if best is None:
                out.append((cur, False, False))
                break
            pos, m = best
            if pos > 0:
                out.append((cur[:pos], False, False))
            out.append((m, False, True))
            cur = cur[pos + len(m):]
    return out


def build_review_blocks(plan: list, utterances: list, batch_id: str) -> list:
    """飞书文档 block 列表（与 build_review_lines 同布局，内容行重点词内联高亮）。

    每行 [HH:MM:SS] 文本 按该片段 keywords 高亮命中词（黄色），
    词义替换点（sanitize-report）加粗下划线标注；标题/来源行不高亮。
    供 feishu_sync doc 子命令写入。
    """
    smap = _sanitize_map(batch_id)
    manifest = read_json(job_dir(batch_id) / "manifest.json")
    episode = _episode_tag(manifest.get("sourcePath", ""))
    blocks = []

    def _el(content: str, hl: bool, mark: bool = False) -> dict:
        # 样式必须嵌在 text_run 里（元素级字段会被 API 静默忽略）
        run = {"content": content}
        if hl:
            run["text_element_style"] = _HL_STYLE
        elif mark:
            run["text_element_style"] = _MARK_STYLE
        return {"text_run": run}

    def _para(segs: list) -> None:
        blocks.append({"block_type": 2, "text": {"elements": [_el(c, hl, mk) for c, hl, mk in segs]}})

    def _h1(s: str) -> None:
        blocks.append({"block_type": 3, "heading1": {"elements": [{"text_run": {"content": s}}]}})

    def _h2(s: str) -> None:
        blocks.append({"block_type": 4, "heading2": {"elements": [{"text_run": {"content": s}}]}})

    _h1(f"选题审阅稿：{batch_id}")
    if utterances:
        u0, u1 = utterances[0], utterances[-1]
        _para([(f"范围：{_clock_sec(u0['start_time'])} - {_clock_sec(u1['end_time'])}（共 {len(utterances)} 句）", False, False)])
    _para([(f"候选 {len(plan)} 条（建议选 ≤15 条），回复格式：选 1,3,5,7…", False, False)])
    for item in plan:
        s, e = item["startUtteranceIndex"], item["endUtteranceIndex"]
        u0, u1 = utterances[s], utterances[e]
        text = "".join(u["text"] for u in utterances[s:e + 1])
        # 审阅高亮词表 = 语义 keywords（整片段命中）+ 按行从片段高频实词里选
        plan_kws = item.get("keywords") or []
        freq = _clip_word_freq(utterances, s, e)
        _h2(f"D{item['index']}｜{_composed_title(item)}")
        _para([(_source_line(episode, u0, u1, text), False, False)])
        for k in range(s, e + 1):
            u = utterances[k]
            line = f"[{_clock_sec(u['start_time'])}] {u['text']}"
            segs = _highlight_segments(line, _line_highlights(u["text"], freq, plan_kws))
            _para(_mark_segments(segs, smap.get(k, [])))
    return blocks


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
    plan = preflight_plan(plan_raw, utterances_len, clip_texts, utterances)

    # 产出 <15 个有效片段时，放大范围重试一次。
    # 注意：重试结果与第一轮结果合并取并集（按 U 区间去重）——重试方差大，
    # 实测出现过第一轮 4 个有效、重试只剩 1 个，直接替换会把好选题丢掉。
    if len(plan) < 15 and args.max_topics <= 20:
        print(f"      有效片段仅 {len(plan)} 个，放大到 {args.max_topics + 5} 重试一次…")
        try:
            plan_raw2 = find_plan(review_text, args.intent, args.max_topics + 5, utterances_len)
            clip_texts2 = [
                "".join(u["text"] for u in utterances[p["startUtteranceIndex"]:p["endUtteranceIndex"] + 1])
                if isinstance(p, dict) and p.get("startUtteranceIndex") is not None else ""
                for p in plan_raw2
            ]
            plan2 = preflight_plan(plan_raw2, utterances_len, clip_texts2, utterances)
        except SystemExit:
            # 重试零产出不中断：保留第一轮结果继续
            plan2 = []
        # 去重按「起点句号」：同一起点视为同一段素材，保留时长更长的一版
        # （模型常对同一段给出 28s/31s/38s 等不同终点，全留会造成近重复选题）
        seen = {}
        for p in plan:
            seen[p["startUtteranceIndex"]] = p
        for p in plan2:
            s = p["startUtteranceIndex"]
            old = seen.get(s)
            if old is None:
                seen[s] = p
            elif p["endUtteranceIndex"] - p["startUtteranceIndex"] > \
                    old["endUtteranceIndex"] - old["startUtteranceIndex"]:
                seen[s] = p
        plan = sorted(seen.values(), key=lambda p: p["index"])
        print(f"      合并去重后共 {len(plan)} 个有效片段")

    if not plan:
        raise SystemExit("DeepSeek 未产出任何通过校验的选题，已终止。")

    write_json(d / "semantic-plan.json", plan)
    manifest = read_json(d / "manifest.json")
    rows = build_feishu_rows(plan, utterances, manifest.get("sourcePath", ""))
    write_json(d / "feishu-rows.json", {"batchId": args.job, "rows": rows})
    write_review_doc(plan, utterances, args.job)
    artifacts = {
        "plan": "semantic-plan.json",
        "feishuRows": "feishu-rows.json",
        "reviewDoc": "选题审阅稿.md",
        "topics": len(plan),
    }
    # 重跑容忍：已到 planned 或更后（awaiting_selection/selected）时只更新产物，不回退阶段
    from .core.job import STAGES as _S, update_manifest as _um
    if _S.index(read_json(d / "manifest.json").get("stage", "created")) < _S.index("planned"):
        advance_stage(args.job, "planned", artifacts=artifacts)
    else:
        _um(args.job, status="ok", error=None, artifacts=artifacts)
    print(f"[完成] {len(plan)} 个选题 → semantic-plan.json / 选题审阅稿.md / feishu-rows.json")
    for item in plan:
        kw = "、".join(item["keywords"]) or "（无）"
        print(f"      {item['index']:>2} [{ms_to_clock(utterances[item['startUtteranceIndex']]['start_time'])}"
              f"-{ms_to_clock(utterances[item['endUtteranceIndex']]['end_time'])}] {item['title']} ｜ 重点词：{kw}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
