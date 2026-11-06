#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""旧本地启发式选题兼容工具。

正式流程使用 pipeline.topic_agent + pipeline.title_agent。本模块保留通用的
飞书行/审阅稿构造函数和旧批次兼容入口，不再作为默认选题 Agent。

不调用外部 API，基于以下启发式规则：
1. 情绪标记（HAPPY/SURPRISED/ANGRY）的句子优先
2. 有掌声/笑声的片段优先
3. 长连续语段（完整表达）优先
4. 问句后的回答段落优先

用法：
  python -m pipeline.topics_local --job b20260807_141530_3f2a [--max-topics 20]
"""
import argparse
import json
import re
import sys
from pathlib import Path

from .config import ensure_utf8_stdout
from .core.job import job_dir, require_stage, advance_stage, read_manifest
from .core.utils import is_punct, ms_to_clock, read_json, write_json
from .topic_agent import MAX_DURATION_S, MIN_DURATION_S

# 适用账号
ACCOUNTS = ["研究院星座号", "商学院商业号"]
HIGHLIGHT_PENDING_MARKER = "待高光Agent审核"
NO_HIGHLIGHT_MARKER = "运用视频本身前5秒"
MIN_CLIP_S = MIN_DURATION_S
MAX_CLIP_S = MAX_DURATION_S
MAX_EXTEND_S = 20.0


def _normalize_account(raw) -> list:
    """account 归一化为 1~2 个账号的数组。"""
    if isinstance(raw, str):
        raw = raw.strip()
        if raw in ACCOUNTS:
            return [raw]
        return list(ACCOUNTS)
    if isinstance(raw, (list, tuple)):
        vals = [str(x).strip() for x in raw if str(x).strip() in ACCOUNTS]
        return vals or list(ACCOUNTS)
    return list(ACCOUNTS)


def _account_counts(plan: list) -> dict:
    counts = {a: 0 for a in ACCOUNTS}
    for p in plan:
        for a in p.get("account") or []:
            if a in counts:
                counts[a] += 1
    return counts


def _account_tag(item: dict) -> str:
    acc = [a for a in (item.get("account") or []) if a in ACCOUNTS]
    return "、".join(acc)


def _heading(item: dict) -> str:
    tag = _account_tag(item)
    return f"D{item['index']}｜[{tag}] {_composed_title(item)}" if tag \
        else f"D{item['index']}｜{_composed_title(item)}"


def _composed_title(item: dict) -> str:
    tl = item.get("titleLines") or []
    if len(tl) >= 2:
        return f"{tl[0]}：{tl[1]}"
    if len(tl) == 1:
        return str(tl[0])
    return str(item.get("title", ""))


def _clock_sec(ms: float) -> str:
    return ms_to_clock(ms, with_ms=False)


def _fmt_range(u0: dict, u1: dict) -> str:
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


def _episode_tag(source_path: str) -> str:
    m = re.search(r"\((\d+)\)", Path(source_path).name)
    if not m:
        return "正片"
    n = int(m.group(1))
    return "上集" if n == 1 else "下集" if n == 2 else f"第{n}集"


def _score_segment(utterances: list, s: int, e: int) -> float:
    """给片段打分：情绪+掌声+长度+问句回答。"""
    score = 0.0
    for i in range(s, e + 1):
        u = utterances[i]
        # 情绪标记加分
        emotion = u.get("emotion", "NEUTRAL")
        if emotion in ("HAPPY", "SURPRISED"):
            score += 2.0
        elif emotion == "ANGRY":
            score += 1.5
        # 掌声加分（注意：has_laughter 在 SenseVoice 中可能全为 true，不使用）
        if u.get("has_applause"):
            score += 3.0
        # 问句加分（问号后的内容更可能是回答）
        if "?" in u["text"] or "？" in u["text"]:
            score += 1.0
    # 长度加分（太短的片段扣分）
    dur = (utterances[e]["end_time"] - utterances[s]["start_time"]) / 1000
    if dur >= MIN_CLIP_S:
        score += 5.0
    if dur >= 60:
        score += 3.0
    return score


def _find_question_answer_pairs(utterances: list) -> list:
    """找问句+回答的配对。"""
    pairs = []
    for i, u in enumerate(utterances):
        text = u["text"]
        if "?" in text or "？" in text:
            # 找问句后的回答
            answer_start = i + 1
            if answer_start >= len(utterances):
                continue
            # 找回答的结束（下一个问句或长停顿）
            answer_end = answer_start
            for j in range(answer_start, min(answer_start + 20, len(utterances))):
                next_text = utterances[j]["text"]
                if "?" in next_text or "？" in next_text:
                    break
                answer_end = j
            pairs.append((i, answer_end))
    return pairs


def _find_emotion_segments(utterances: list) -> list:
    """找情绪高涨的片段。"""
    segments = []
    for i, u in enumerate(utterances):
        emotion = u.get("emotion", "NEUTRAL")
        if emotion in ("HAPPY", "SURPRISED", "ANGRY"):
            # 向前后扩展找完整片段
            s = max(0, i - 3)
            e = min(len(utterances) - 1, i + 3)
            segments.append((s, e))
    return segments


def _find_applause_segments(utterances: list) -> list:
    """找有掌声的片段。"""
    segments = []
    for i, u in enumerate(utterances):
        if u.get("has_applause"):
            s = max(0, i - 2)
            e = min(len(utterances) - 1, i + 5)
            segments.append((s, e))
    return segments


def _merge_overlapping(segments: list, min_gap: int = 3) -> list:
    """合并重叠的片段。"""
    if not segments:
        return []
    segments.sort()
    merged = [segments[0]]
    for s, e in segments[1:]:
        last_s, last_e = merged[-1]
        if s <= last_e + min_gap:
            merged[-1] = (last_s, max(last_e, e))
        else:
            merged.append((s, e))
    return merged


def _extract_title(utterances: list, s: int, e: int) -> str:
    """从片段中提取标题。"""
    # 取前两句作为标题基础
    title_parts = []
    for i in range(s, min(s + 2, e + 1)):
        text = utterances[i]["text"]
        # 截取前20字
        if len(text) > 20:
            text = text[:20] + "..."
        title_parts.append(text)
    return "：".join(title_parts) if title_parts else "未命名片段"


def _extract_keywords(utterances: list, s: int, e: int) -> list:
    """从片段中提取关键词。"""
    # 简单的关键词提取：找高频词
    word_freq = {}
    for i in range(s, e + 1):
        text = utterances[i]["text"]
        # 去标点，按字分割
        clean = re.sub(r'[^\w]', '', text)
        for j in range(len(clean) - 1):
            word = clean[j:j+2]
            if len(word) == 2:
                word_freq[word] = word_freq.get(word, 0) + 1
    # 按频率排序，取前5个
    sorted_words = sorted(word_freq.items(), key=lambda x: x[1], reverse=True)
    return [w for w, f in sorted_words[:5] if f >= 2]


def find_topics_local(utterances: list, max_topics: int = 20) -> list:
    """本地启发式选题。"""
    n = len(utterances)
    if n == 0:
        return []

    # 收集所有候选片段
    candidates = []

    # 1. 问句回答对
    qa_pairs = _find_question_answer_pairs(utterances)
    for s, e in qa_pairs:
        candidates.append((s, e, "qa"))

    # 2. 情绪高涨片段
    emotion_segs = _find_emotion_segments(utterances)
    for s, e in emotion_segs:
        candidates.append((s, e, "emotion"))

    # 3. 掌声/笑声片段
    applause_segs = _find_applause_segments(utterances)
    for s, e in applause_segs:
        candidates.append((s, e, "applause"))

    # 合并重叠片段
    candidates = _merge_overlapping([(s, e) for s, e, _ in candidates])

    # 打分排序
    scored = []
    for s, e in candidates:
        score = _score_segment(utterances, s, e)
        dur = (utterances[e]["end_time"] - utterances[s]["start_time"]) / 1000
        if dur >= MIN_CLIP_S and dur <= MAX_CLIP_S:
            scored.append((score, s, e))

    scored.sort(reverse=True)
    # 去重（重叠度>60%的只保留分数最高的）
    final = []
    for score, s, e in scored:
        dup = False
        for _, fs, fe in final:
            inter = min(e, fe) - max(s, fs)
            if inter > 0 and inter / max(1, min(e - s, fe - fs)) >= 0.6:
                dup = True
                break
        if not dup:
            final.append((score, s, e))
        if len(final) >= max_topics:
            break

    # 构建 plan
    plan = []
    for idx, (score, s, e) in enumerate(final, 1):
        dur = (utterances[e]["end_time"] - utterances[s]["start_time"]) / 1000
        text = "".join(u["text"] for u in utterances[s:e + 1])
        title = _extract_title(utterances, s, e)
        keywords = _extract_keywords(utterances, s, e)

        plan.append({
            "index": idx,
            "title": f"D{idx}｜{title}",
            "titleLines": [title],
            "coreViewpoint": title,
            "account": list(ACCOUNTS),  # 默认双号
            "keywords": keywords,
            "startUtteranceIndex": s,
            "endUtteranceIndex": e,
            "hook": None,
        })

    return plan


def _extend_to_min(s: int, e: int, utterances: list, min_s: float) -> tuple:
    """时长不足时自动向两端扩展。"""
    n = len(utterances)

    def dur(a, b):
        return (utterances[b]["end_time"] - utterances[a]["start_time"]) / 1000

    added = 0.0
    while dur(s, e) < min_s:
        cand = None
        if e + 1 < n and added + dur(e + 1, e + 1) <= MAX_EXTEND_S:
            cand = ("end", e + 1)
        if cand is None and s - 1 >= 0 and added + dur(s - 1, s - 1) <= MAX_EXTEND_S:
            cand = ("start", s - 1)
        if cand is None:
            break
        side, idx = cand
        if side == "end":
            e = idx
        else:
            s = idx
        added += dur(idx, idx)
    return s, e


def preflight_plan(plan: list, utterances_len: int, utterances: list = None,
                   min_duration_s: float = MIN_CLIP_S,
                   max_duration_s: float = MAX_CLIP_S) -> list:
    """基础校验 + 规整。"""
    if not plan:
        return []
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
                orig_dur = (utterances[e]["end_time"] - utterances[s]["start_time"]) / 1000
                s, e = _extend_to_min(s, e, utterances, min_duration_s)
                dur = (utterances[e]["end_time"] - utterances[s]["start_time"]) / 1000
                if s != int(item["startUtteranceIndex"]) or e != int(item["endUtteranceIndex"]):
                    print(f"      ⏳ 第 {i+1} 个片段时长 {orig_dur:.0f}s < {min_duration_s:.0f}s，"
                          f"自动扩展至 {dur:.0f}s（U{s}-U{e}）")
                assert dur >= min_duration_s, f"时长 {dur:.0f}s < {min_duration_s:.0f}s"
                assert dur <= max_duration_s, f"时长 {dur:.0f}s > {max_duration_s:.0f}s"
            hook = item.get("hook")
            if hook:
                hs = int(hook["startUtteranceIndex"])
                he = int(hook["endUtteranceIndex"])
                assert s <= hs <= he <= e, "hook 必须落在正文 [start,end] 区间内"
            clip_text = "".join(u["text"] for u in utterances[s:e + 1]) if utterances else ""
            keywords = _clean_keywords(item.get("keywords"), clip_text)
            account = _normalize_account(item.get("account"))
            cleaned.append({
                "index": idx,
                "title": title,
                "titleLines": [str(t).strip() for t in title_lines],
                "coreViewpoint": str(item.get("coreViewpoint", "")).strip(),
                "account": account,
                "keywords": keywords,
                "startUtteranceIndex": s,
                "endUtteranceIndex": e,
                "hook": (None if not hook else {
                    "startUtteranceIndex": int(hook["startUtteranceIndex"]),
                    "endUtteranceIndex": int(hook["endUtteranceIndex"]),
                    "appeal": hook.get("appeal") or [],
                    "reason": str(hook.get("reason", "")).strip(),
                    **{key: hook[key] for key in ("quote", "sourceStartMs", "sourceEndMs") if key in hook},
                }),
            })
        except (KeyError, ValueError, AssertionError, TypeError) as ex:
            print(f"      ⚠️ 跳过第 {i+1} 个片段（{ex}）：{json.dumps(item, ensure_ascii=False)[:120]}")
    return cleaned


def _clean_keywords(raw, clip_text: str) -> list:
    """清洗 keywords。"""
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
        if kw not in clip_text:
            continue
        seen.add(kw)
        out.append(kw)
        if len(out) >= 8:
            break
    return out


def _content_lines(utterances: list, s: int, e: int) -> list:
    return [f"[{_clock_sec(u['start_time'])}] {u['text']}" for u in utterances[s:e + 1]]


def material_type_from_manifest(manifest: dict) -> str:
    """Return the one canonical batch material label written to Feishu."""
    origin = ((manifest.get("orchestration") or {}).get("origin") or {})
    return str(origin.get("materialType") or "").strip()


def build_feishu_rows(plan: list, utterances: list, source_path: str,
                       material_type: str = "",
                       default_accounts: list[str] | tuple[str, ...] | None = None,
                       source_manifest: dict | None = None) -> list:
    """plan → 飞书表格行数据。"""
    from .source_display import source_from_manifest
    source_manifest = source_manifest or {"sourcePath": source_path}
    rows = []
    for item in plan:
        s, e = item["startUtteranceIndex"], item["endUtteranceIndex"]
        u0, u1 = utterances[s], utterances[e]
        rows.append({
            "index": item["index"],
            "title": f"D{item['index']}｜{_composed_title(item)}",
            "shortTitle": item.get("shortTitle", ""),
            "videoDescription": item.get("videoDescription", ""),
            "publishTags": item.get("publishTags") or [],
            "source": source_from_manifest(source_manifest, u0["start_time"], u1["end_time"]),
            "coreViewpoint": item.get("coreViewpoint", ""),
            "content": "\n".join(_content_lines(utterances, s, e)),
            "uRange": f"U{str(s).zfill(4)} - U{str(e).zfill(4)}",
            "materialType": material_type,
            "account": item.get("account") or list(default_accounts or ACCOUNTS),
            "status": "待选",
            "highlightContent": HIGHLIGHT_PENDING_MARKER,
            "recordId": None,
        })
    return rows


def write_review_doc(plan: list, utterances: list, batch_id: str) -> None:
    """本地选题审阅稿.md。"""
    lines = [f"# 选题审阅稿：{batch_id}"]
    if utterances:
        u0, u1 = utterances[0], utterances[-1]
        lines.append(f"范围：{_clock_sec(u0['start_time'])} - {_clock_sec(u1['end_time'])}（共 {len(utterances)} 句）")
    lines.append(f"候选 {len(plan)} 条（本地启发式选题）")
    for item in plan:
        s, e = item["startUtteranceIndex"], item["endUtteranceIndex"]
        u0, u1 = utterances[s], utterances[e]
        text = "".join(u["text"] for u in utterances[s:e + 1])
        lines += [
            "",
            f"## {_heading(item)}",
            _source_line(_episode_tag(""), u0, u1, text),
            *[f"    {ln}" for ln in _content_lines(utterances, s, e)],
        ]
    (job_dir(batch_id) / "选题审阅稿.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _build_review_blocks(plan: list, utterances: list, batch_id: str,
                         grouped: bool = False) -> list:
    """把本地选题计划转成飞书文档块；不依赖任何远程选题服务。"""
    manifest = read_json(job_dir(batch_id) / "manifest.json")
    episode = _episode_tag(manifest.get("sourcePath", ""))
    blocks = []

    def text_run(content: str) -> dict:
        return {"text_run": {"content": content}}

    def paragraph(content: str) -> None:
        blocks.append({"block_type": 2, "text": {"elements": [text_run(content)]}})

    def heading1(content: str) -> None:
        blocks.append({"block_type": 3, "heading1": {"elements": [text_run(content)]}})

    def heading2(content: str) -> None:
        blocks.append({"block_type": 4, "heading2": {"elements": [text_run(content)]}})

    def append_item(item: dict) -> None:
        s, e = item["startUtteranceIndex"], item["endUtteranceIndex"]
        u0, u1 = utterances[s], utterances[e]
        clip_text = "".join(u["text"] for u in utterances[s:e + 1])
        heading2(_heading(item))
        paragraph(_source_line(episode, u0, u1, clip_text))
        for line in _content_lines(utterances, s, e):
            paragraph(line)

    heading1(f"选题审阅稿：{batch_id}")
    if utterances:
        paragraph(
            f"范围：{_clock_sec(utterances[0]['start_time'])} - "
            f"{_clock_sec(utterances[-1]['end_time'])}（共 {len(utterances)} 句）")
    if grouped:
        counts = _account_counts(plan)
        paragraph(
            f"候选 {len(plan)} 条；研究院星座号 {counts['研究院星座号']} / "
            f"商学院商业号 {counts['商学院商业号']}（双号双计）")
        for account in ACCOUNTS:
            items = [item for item in plan if account in (item.get("account") or [])]
            heading2(f"{account} · {len(items)} 条")
            for item in items:
                append_item(item)
    else:
        paragraph(f"候选 {len(plan)} 条")
        for item in plan:
            append_item(item)
    return blocks


def build_review_blocks(plan: list, utterances: list, batch_id: str) -> list:
    return _build_review_blocks(plan, utterances, batch_id, grouped=False)


def build_review_blocks_by_account(plan: list, utterances: list, batch_id: str) -> list:
    return _build_review_blocks(plan, utterances, batch_id, grouped=True)


def main() -> int:
    ensure_utf8_stdout()
    ap = argparse.ArgumentParser(description="本地选题环节（启发式方法）")
    ap.add_argument("--job", required=True, help="batch-id")
    ap.add_argument("--max-topics", type=int, default=20, help="最多出几个选题")
    args = ap.parse_args()

    require_stage(args.job, "corrected")
    d = job_dir(args.job)
    source = read_json(d / "semantic-source.json")
    utterances = source["result"]["utterances"]
    utterances_len = len(utterances)
    print(f"[本地选题] {args.job}：{utterances_len} 句，启发式选题 ≤{args.max_topics} 个…")

    plan = find_topics_local(utterances, args.max_topics)
    plan = preflight_plan(plan, utterances_len, utterances)

    if not plan:
        print("⚠️ 未产出任何选题")
        return 1

    manifest = read_json(d / "manifest.json")
    source_path = manifest.get("sourcePath", manifest.get("video", ""))
    material_type = material_type_from_manifest(manifest)
    rows = build_feishu_rows(plan, utterances, source_path, material_type, source_manifest=manifest)
    write_json(d / "feishu-rows.json", {"batchId": args.job, "rows": rows})
    write_review_doc(plan, utterances, args.job)

    artifacts = {
        "plan": "semantic-plan.json",
        "feishuRows": "feishu-rows.json",
        "reviewDoc": "选题审阅稿.md",
        "topics": len(plan),
    }
    write_json(d / "semantic-plan.json", plan)
    advance_stage(args.job, "planned", artifacts=artifacts)

    counts = _account_counts(plan)
    print(f"[完成] {len(plan)} 个选题 → semantic-plan.json / 选题审阅稿.md / feishu-rows.json")
    print(f"      适用账号（双号双计）：研究院星座号 {counts['研究院星座号']} / "
          f"商学院商业号 {counts['商学院商业号']}")
    for item in plan:
        kw = "、".join(item["keywords"]) or "（无）"
        tag = _account_tag(item) or "未标注"
        print(f"      {item['index']:>2} [{tag}] "
              f"[{ms_to_clock(utterances[item['startUtteranceIndex']]['start_time'])}"
              f"-{ms_to_clock(utterances[item['endUtteranceIndex']]['end_time'])}] "
              f"{item['title']} ｜ 重点词：{kw}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
