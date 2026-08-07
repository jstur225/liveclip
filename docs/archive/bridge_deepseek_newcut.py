#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
bridge_deepseek_newcut.py —— 「faster-whisper 转写 + DeepSeek 选片 + newcut 渲染」桥接

为什么需要它：
  newcut 的 ASR 环节默认依赖豆包 / Whisper，且其语义源（semantic-source.json）的
  词级时间戳本来由豆包提供；若直接把 ASR 的 SRT 喂给 `process`，words 会被置空，
  导致渲染出的片子没有烧录字幕。本脚本用 faster-whisper（本地 ctranslate2 模型，
  模型放 models/faster-whisper-large-v3）直接产出带词级时间戳的
  semantic-source.json（绕过豆包），再让 DeepSeek（OpenAI 兼容接口，复用你的 key）
  按 newcut 的语义计划契约挑选高光并生成 semantic-plan.json，最后调用 newcut 的
  render 完成字幕烧录 + 双行标题 + 钩子开场 + 废话清理。

背景：之前用 FunASR/Paraformer，其 sentence_timestamp 在长视频上非线性漂移
  （中段最多偏 ~170s），字幕与声音错位；faster-whisper 词级时间戳基准准确，
  已用 _whisper_probe.py 验证（预期落点误差 < 1s）。

依赖（在本机已有的 venv 里）：faster-whisper, openai
  venv: C:/Users/Win11/.workbuddy/binaries/python/envs/default/Scripts/python.exe

环境变量（.env 同目录或 --env-file 指定，Key 不会被打印）：
  DEEPSEEK_API_KEY   必填
  DEEPSEEK_BASE_URL  可选，默认 https://api.deepseek.com/v1
  DEEPSEEK_MODEL     可选，默认 deepseek-chat
  WHISPER_MODEL_DIR  可选，faster-whisper 模型目录，默认项目 models/faster-whisper-large-v3

用法：
  # 快速验证：只转写前 90 秒并产出切片
  python bridge_deepseek_newcut.py "D:/ai/7.30杭州留下沙龙(2)-2026-07-30_15_33_44.mp4" --audio-limit 90

  # 全量跑
  python bridge_deepseek_newcut.py "D:/ai/7.30杭州留下沙龙(2)-2026-07-30_15_33_44.mp4" --out "D:/ai/newcut-out"

  # 复用已生成的语义源 / 计划，跳过对应环节
  python bridge_deepseek_newcut.py VIDEO --skip-asr --semantic-source out/semantic-source.json
  python bridge_deepseek_newcut.py VIDEO --plan out/semantic-plan.json
"""

import os
import re
import json
import sys
import argparse
import unicodedata
import subprocess
from pathlib import Path
from datetime import datetime


# ----------------------------------------------------------------------------
# .env 加载（Key 不打印）
# ----------------------------------------------------------------------------
def load_env_file(path) -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_LOCAL_ROOT = Path(__file__).resolve().parent
load_env_file(_LOCAL_ROOT / ".env")
load_env_file(_LOCAL_ROOT / ".env.local")

DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")

DEFAULT_NODE = r"C:\Users\Win11\.workbuddy\binaries\node\versions\22.22.2\node.exe"
DEFAULT_FFMPEG = str(_LOCAL_ROOT / "ffmpeg" / "bin" / "ffmpeg.exe")

PUNCT = set("，。！？、；：,.!?;:…—~·\"'“”‘’（）()[]【】《》<>「」『』\n\r\t ")


def is_punct(ch: str) -> bool:
    if ch in PUNCT:
        return True
    cat = unicodedata.category(ch)
    return cat.startswith("P") or cat == "Zs" or ch.isspace()


# ----------------------------------------------------------------------------
# 时间工具（与 newcut 的 secondsToClock 对齐：HH:MM:SS.mmm）
# ----------------------------------------------------------------------------
def ms_to_clock(ms: float, with_ms: bool = True) -> str:
    sec = max(0.0, ms / 1000.0)
    whole = int(sec)
    h = whole // 3600
    m = (whole % 3600) // 60
    s = whole % 60
    base = f"{h:02d}:{m:02d}:{s:02d}"
    if not with_ms:
        return base
    millis = round((sec - whole) * 1000)
    return f"{base}.{millis:03d}"


# ----------------------------------------------------------------------------
# 步骤 1：抽音频
# ----------------------------------------------------------------------------
def extract_audio(video: str, ffmpeg: str, audio: str, limit: int = None) -> None:
    cmd = [ffmpeg, "-y", "-i", video]
    if limit:
        cmd += ["-t", str(limit)]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-f", "wav", audio]
    print(f"[1] 抽取音频 → {audio}" + (f"（仅前 {limit}s，用于快速验证）" if limit else ""))
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ----------------------------------------------------------------------------
# 步骤 2：faster-whisper 转写 + 提取词级时间戳
# ----------------------------------------------------------------------------
def transcribe(audio: str) -> list:
    """返回 newcut 格式的 utterances 列表（含 words 词级时间戳）。

    引擎：faster-whisper（ctranslate2 本地模型目录，默认项目 models/ 下，
    可用环境变量 WHISPER_MODEL_DIR 覆盖）。faster-whisper 的 words 是整词/子词，
    这里拆成单字符并按字数线性分摊时间戳，保持 words 与「非标点字符」1:1 对齐
    （correct_transcript 的纠错映射依赖此约束）。
    """
    print("[2] faster-whisper 中文转写（首次加载模型请稍候）…")
    from faster_whisper import WhisperModel

    # small 模型：CPU 上快 ~5-8x，文字质量由 DeepSeek 纠错兜底；
    # 若要更高转写质量可换 large-v3（模型目录 models/ 下各版本并存）。
    model_dir = os.environ.get(
        "WHISPER_MODEL_DIR",
        str(_LOCAL_ROOT / "models" / "faster-whisper-small"),
    )
    model = WhisperModel(model_dir, device="cpu", compute_type="int8", num_workers=4)
    segments, _ = model.transcribe(
        audio,
        language="zh",
        word_timestamps=True,
        vad_filter=True,
        initial_prompt="以下是普通话的句子。",
    )

    utterances = []
    for seg in segments:
        text = (seg.text or "").strip()
        if not text:
            continue
        content = [c for c in text if not is_punct(c)]

        # 整词/子词 → 单字符，按字符数把该词的时间戳线性分摊（毫秒）
        words = []
        for w in seg.words or []:
            chars = [c for c in (w.word or "").strip() if not is_punct(c)]
            if not chars:
                continue
            ws, we = w.start * 1000.0, w.end * 1000.0
            n = len(chars)
            for k, ch in enumerate(chars):
                words.append({
                    "text": ch,
                    "start_time": int(round(ws + (we - ws) * k / n)),
                    "end_time": int(round(ws + (we - ws) * (k + 1) / n)),
                })

        # 兜底：字符数与分词结果对不上时（faster-whisper 偶发缺词），
        # 按整句均匀分摊，保证 words 与 content 严格 1:1。
        if len(words) != len(content) and content:
            start, end = seg.start * 1000.0, seg.end * 1000.0
            n = len(content)
            words = [
                {"text": ch,
                 "start_time": int(round(start + (end - start) * k / n)),
                 "end_time": int(round(start + (end - start) * (k + 1) / n))}
                for k, ch in enumerate(content)
            ]

        if words:
            start, end = words[0]["start_time"], words[-1]["end_time"]
        else:
            start, end = int(round(seg.start * 1000.0)), int(round(seg.end * 1000.0))

        utterances.append({
            "start_time": int(start),
            "end_time": int(end),
            "text": text,
            "words": words,
        })
    print(f"      转写出 {len(utterances)} 句，含词级时间戳")
    return utterances


def write_transcript_json(utterances, path: str) -> None:
    rows = [{
        "start": u["start_time"] / 1000.0,
        "end": u["end_time"] / 1000.0,
        "text": u["text"],
    } for u in utterances]
    Path(path).write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


# ----------------------------------------------------------------------------
# 步骤 3：生成语义源 + 审阅稿（U 编号为 0 基 rawIndex）
# ----------------------------------------------------------------------------
def build_semantic_source(utterances: list) -> dict:
    return {"result": {"utterances": utterances}}


def write_review_md(utterances, video_name: str, duration_ms: float, path: str) -> str:
    lines = [
        "# 全量语义审阅稿",
        "",
        f"- 源视频：{video_name}",
        f"- 视频时长：{ms_to_clock(duration_ms)}",
        f"- 原始句段：{len(utterances)}",
        "- U 编号是最终计划唯一允许引用的边界标识（0 基，U0000 = 第 0 句）。",
        "",
    ]
    for i, u in enumerate(utterances):
        lines.append(
            f"- [U{str(i).zfill(4)}] "
            f"[{ms_to_clock(u['start_time'])} - {ms_to_clock(u['end_time'])}] {u['text']}"
        )
    lines.append("")
    text = "\n".join(lines)
    Path(path).write_text(text, encoding="utf-8")
    return text


# ----------------------------------------------------------------------------
# 步骤 2.5：DeepSeek 语义纠错（纠正 Paraformer 的同音/近音错别字）
# ----------------------------------------------------------------------------
def correct_transcript(utterances: list, batch_size: int = 80) -> list:
    """用 DeepSeek 按上下文纠正 Paraformer 的识别错误。

    关键约束：只替换「错的汉字」，不增删任何非标点汉字 —— 因为词级时间戳是
    按非标点字符一一对齐的，一旦字数变化，字幕时间就会错位。标点可酌情修正，
    不影响时间戳。若模型返回的某句非标点字数与原文不一致，则该句放弃纠错
    （回退原始识别），以保护时间戳安全。
    """
    api_key = os.environ.get("DEEPSEEK_API_KEY", "")
    if not api_key:
        raise SystemExit("缺少 DEEPSEEK_API_KEY：请用环境变量或 .env 提供（不要贴在对话里）。")

    from openai import OpenAI
    client = OpenAI(api_key=api_key, base_url=DEEPSEEK_BASE_URL)

    system_prompt = (
        "你是中文语音识别纠错专家，负责修正口语化中文直播转写里的识别错误。"
        "常见错误类型：同音字、近音字、方言音误识，以及把专有名词/影视名/英文术语识别错。"
        "务必逐句、逐字检查，把明显识别错的字恢复正确用字——尤其是：\n"
        "1) 影视/书名/品牌/人名/地名（例如『大话西游』常被误识为『大花之购』、『像模像样』"
        "误识为『雪沃正儿八经』）；\n"
        "2) 英文缩写与术语（例如『PTSD』常被误识为『PDSD』）；\n"
        "3) 任何让句子读起来不通顺、不合语境的错字。\n"
        "不要因为句子多就跳过明显错误；宁可多修可信的，也不要留下明显错字。"
    )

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
        resp = client.chat.completions.create(
            model=DEEPSEEK_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
            response_format={"type": "json_object"},
        )
        content = resp.choices[0].message.content or "{}"
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.S)
        try:
            data = json.loads(content)
            corr = data.get("corrections") or []
        except Exception:
            corr = []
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


# ----------------------------------------------------------------------------
# 步骤 4：DeepSeek 生成语义计划
# ----------------------------------------------------------------------------
def find_plan(review_text: str, intent: str, max_clips: int, utterances_len: int) -> list:
    api_key = os.environ.get("DEEPSEEK_API_KEY", "")
    if not api_key:
        raise SystemExit("缺少 DEEPSEEK_API_KEY：请用环境变量或 .env 提供（不要贴在对话里）。")

    from openai import OpenAI

    client = OpenAI(api_key=api_key, base_url=DEEPSEEK_BASE_URL)

    intent_line = f"用户重点关注：{intent}。" if intent else "挑选整体最精彩、最适合传播的内容。"

    system_prompt = (
        "你是一个短视频切片专家，擅长从直播/口播录像的中文转写里挑出最适合做成短视频的高光片段。"
        "你会拿到一份带 U 编号的《语义审阅稿》，每行一句，U 编号是 0 基序号（U0000 = 第 0 句，"
        "U0001 = 第 1 句，依此类推）。你需要输出符合 newcut 语义计划契约的 JSON 数组。"
    )
    user_prompt = f"""下面是带 U 编号的直播转写审阅稿。{intent_line}

请挑出最多 {max_clips} 个高光片段，要求：
- 每个片段是一个「完整观点」：向前补齐必要背景，向后读到论证/案例/回扣完成，不要截断。
- 单片段时长建议 30 秒 ~ 3 分钟；相邻片段内容不要重复。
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
- 只输出 JSON，不要任何解释或代码围栏。

语义审阅稿：
{review_text}
"""
    print("[3] 调用 DeepSeek 分析高光并生成语义计划…")
    resp = client.chat.completions.create(
        model=DEEPSEEK_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.3,
        response_format={"type": "json_object"},
    )
    content = resp.choices[0].message.content or "{}"
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.S)
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", content, flags=re.S)
        data = json.loads(m.group(0)) if m else []

    if isinstance(data, dict):
        data = data.get("plan", data.get("clips", data.get("highlights", [])))
    if not isinstance(data, list):
        raise SystemExit("DeepSeek 返回的不是数组，请检查输出。")
    return data


def preflight_plan(plan: list, utterances_len: int) -> list:
    """基础校验 + 规整，避免把明显错误丢给 newcut 才报错。"""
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
            cleaned.append({
                "index": idx,
                "title": title,
                "titleLines": [str(t).strip() for t in title_lines],
                "coreViewpoint": str(item.get("coreViewpoint", "")).strip(),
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


# ----------------------------------------------------------------------------
# 步骤 5：调用 newcut render
# ----------------------------------------------------------------------------
def render(video: str, semantic_source: str, plan: str, output: str,
           node: str, newcut_root: str) -> None:
    print("[4] 调用 newcut render（字幕烧录 + 标题 + 钩子）…")
    cmd = [
        node, "scripts/newcut.mjs", "render",
        "--video", video,
        "--transcript", semantic_source,
        "--plan", plan,
        "--output", output,
    ]
    # newcut.mjs 会自动把自带的 ffmpeg/bin 加进 PATH，这里在它的根目录运行即可。
    subprocess.run(cmd, cwd=newcut_root, check=True)


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Paraformer + DeepSeek + newcut 无豆包桥接")
    ap.add_argument("video", help="本地视频文件路径")
    ap.add_argument("--out", default=None, help="输出目录（默认 <本脚本目录>/output/bridge/<job>）")
    ap.add_argument("--ffmpeg", default=DEFAULT_FFMPEG, help="ffmpeg 路径（默认用项目自带）")
    ap.add_argument("--node", default=DEFAULT_NODE, help="node 可执行文件路径")
    ap.add_argument("--intent", default="", help="重点关注的内容类型")
    ap.add_argument("--max-clips", type=int, default=6, help="最多切几个片段")
    ap.add_argument("--audio-limit", type=int, default=None, help="只转写前 N 秒（快速验证用）")
    ap.add_argument("--env-file", default=None, help="指定 .env 文件路径（含 DEEPSEEK_API_KEY）")
    ap.add_argument("--skip-asr", action="store_true", help="跳过 ASR，直接用 --semantic-source")
    ap.add_argument("--semantic-source", default=None, help="已有 semantic-source.json（配合 --skip-asr）")
    ap.add_argument("--plan", default=None, help="已有 semantic-plan.json，跳过 DeepSeek 直接渲染")
    ap.add_argument("--correct", action="store_true",
                    help="（配合 --skip-asr）对已加载的 semantic-source.json 重新执行 DeepSeek 纠错")
    ap.add_argument("--no-correct", action="store_true",
                    help="关闭自动纠错（ASR 后默认会跑一次 DeepSeek 纠错）")
    args = ap.parse_args()

    if args.env_file:
        for _k in ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL"):
            os.environ.pop(_k, None)
        load_env_file(args.env_file)

    newcut_root = str(_LOCAL_ROOT)
    if args.out:
        out_dir = Path(args.out)
    else:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = _LOCAL_ROOT / "output" / "bridge" / f"job-{ts}"
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_audio = str(out_dir / "audio_tmp.wav")
    semantic_source_path = args.semantic_source or str(out_dir / "semantic-source.json")
    plan_path = args.plan or str(out_dir / "semantic-plan.json")

    # ---- 转写 ----
    if args.skip_asr:
        print("[1-2] 跳过 ASR，读取已有语义源：", semantic_source_path)
        utterances = json.loads(Path(semantic_source_path).read_text(encoding="utf-8"))["result"]["utterances"]
        if args.correct:
            print("[2.5] 对已加载的语义源执行 DeepSeek 语义纠错…")
            utterances = correct_transcript(utterances)
            semantic_source_path = str(out_dir / "semantic-source.json")
            src = build_semantic_source(utterances)
            Path(semantic_source_path).write_text(json.dumps(src, ensure_ascii=False, indent=2), encoding="utf-8")
            dur_ms = max((u["end_time"] for u in utterances), default=0)
            write_review_md(utterances, Path(args.video).name, dur_ms, str(out_dir / "语义审阅稿.md"))
            print("      已写出纠错后的 semantic-source.json / 语义审阅稿.md（旧源未改动）")
    else:
        extract_audio(args.video, args.ffmpeg, tmp_audio, args.audio_limit)
        utterances = transcribe(tmp_audio)
        if not args.no_correct:
            print("[2.5] 调用 DeepSeek 对转写做语义纠错（纠正同音错别字）…")
            utterances = correct_transcript(utterances)
        src = build_semantic_source(utterances)
        Path(semantic_source_path).write_text(json.dumps(src, ensure_ascii=False, indent=2), encoding="utf-8")
        write_transcript_json(utterances, str(out_dir / "transcript.json"))
        # 估算总时长用于审阅稿表头
        dur_ms = max((u["end_time"] for u in utterances), default=0)
        review_text = write_review_md(utterances, Path(args.video).name, dur_ms,
                                      str(out_dir / "语义审阅稿.md"))
        print(f"      已写出 semantic-source.json / transcript.json / 语义审阅稿.md")

    utterances_len = len(utterances)

    # ---- 计划 ----
    if args.plan:
        print("[3] 跳过 DeepSeek，读取已有计划：", plan_path)
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    else:
        review_text = Path(out_dir / "语义审阅稿.md").read_text(encoding="utf-8") \
            if not args.skip_asr else write_review_md(
                utterances, Path(args.video).name,
                max((u["end_time"] for u in utterances), default=0),
                str(out_dir / "语义审阅稿.md"))
        plan_raw = find_plan(review_text, args.intent, args.max_clips, utterances_len)
        plan = preflight_plan(plan_raw, utterances_len)
        Path(plan_path).write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"      已写出 semantic-plan.json（{len(plan)} 个片段）")

    # ---- 渲染 ----
    render(args.video, semantic_source_path, plan_path, str(out_dir), args.node, newcut_root)

    print("\n[完成] 输出目录：", out_dir.resolve())
    print("  - semantic-source.json   带词级时间戳的语义源")
    print("  - 语义审阅稿.md          U 编号审阅稿")
    print("  - semantic-plan.json     DeepSeek 生成的切片计划")
    print("  - <NN>_*.mp4             切片视频（已烧录字幕/标题/钩子）")
    print("  - subtitles/             各切片对应的 .ass 字幕")


if __name__ == "__main__":
    main()
