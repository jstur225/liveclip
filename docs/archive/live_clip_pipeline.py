#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
live_clip_pipeline.py —— 直播录屏自动切片流水线（定制版）

流程：
  1. ffmpeg 从视频抽取单声道 16k 音频
  2. funasr + Paraformer（中文）转写，输出带时间戳的字幕片段
  3. 把转写文本切块，送给 DeepSeek，让它挑出最适合做短视频的高光时刻
  4. ffmpeg 按高光时间段切片，可选烧录字幕，输出 mp4 + 汇总

依赖（pip install）：
  funasr openai

环境变量：
  DEEPSEEK_API_KEY   必填，DeepSeek 的 API Key（也可放进脚本同目录的 .env，或用 --env-file 指定）
  DEEPSEEK_BASE_URL  可选，默认 https://api.deepseek.com/v1
  DEEPSEEK_MODEL     可选，默认 deepseek-chat

安全提示：Key 不要贴在对话里。在脚本同目录放一个 .env 文件，内容：
  DEEPSEEK_API_KEY=sk-你的key
脚本运行时会自动读取，且不会把 Key 打印出来。

用法示例：
  python live_clip_pipeline.py "D:/live/录屏.mp4" --out "D:/live/out" --intent "带货讲解和互动爆点" --ffmpeg "D:/剪映/JianyingPro/10.8.0.14162/ffmpeg.exe"
  python live_clip_pipeline.py "D:/live/录屏.mp4" --env-file "D:/secret/deepseek.env" --ffmpeg "D:/剪映/JianyingPro/10.8.0.14162/ffmpeg.exe"
  # 手动模式（跳过 AI）：按你指定的时间段切片
  python live_clip_pipeline.py "D:/live/录屏.mp4" --clips "D:/live/clips.json" --ffmpeg "D:/剪映/JianyingPro/10.8.0.14162/ffmpeg.exe" --out "D:/live/out"
"""

import os
import re
import sys
import json
import subprocess
import argparse
from pathlib import Path
from datetime import datetime


# ----------------------------------------------------------------------------
# .env 加载（避免把 Key 写进对话 / 仓库）
# ----------------------------------------------------------------------------
def load_env_file(path) -> None:
    """从 .env 读取 KEY=VALUE 注入 os.environ（仅当该变量尚未设置）。Key 不会被打印。"""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


# 自动加载脚本同目录下的 .env（若存在）
load_env_file(Path(__file__).resolve().parent / ".env")


# ----------------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------------
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")


def ts_to_sec(ts) -> float:
    """把 HH:MM:SS / MM:SS / SS 字符串，或数字（秒），转成秒。"""
    if isinstance(ts, (int, float)):
        return float(ts)
    ts = str(ts).strip()
    parts = ts.split(":")
    parts = [float(p) for p in parts]
    while len(parts) < 3:
        parts.insert(0, 0.0)
    h, m, s = parts
    return h * 3600 + m * 60 + s


def sec_to_ts(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


# ----------------------------------------------------------------------------
# 步骤 1：抽音频
# ----------------------------------------------------------------------------
def extract_audio(video_path: str, ffmpeg: str, audio_path: str) -> None:
    cmd = [
        ffmpeg, "-y", "-i", video_path,
        "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", audio_path,
    ]
    print(f"[1/4] 抽取音频 → {audio_path}")
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ----------------------------------------------------------------------------
# 步骤 2：Paraformer 中文转写（带时间戳）
# ----------------------------------------------------------------------------
def transcribe(audio_path: str):
    """返回 [{start, end, text}]，时间单位为秒。"""
    print("[2/4] Paraformer 中文转写中（首次会下载模型，请稍候）…")
    from funasr import AutoModel

    model = AutoModel(
        model="paraformer-zh",
        vad_model="fsmn-vad",
        punc_model="ct-punc",
        disable_update=True,
        # 自动用 GPU，没有就回退 CPU
    )

    res = model.generate(
        input=audio_path,
        batch_size_s=300,
        return_spk_res=False,
        sentence_timestamp=True,  # 关键：拿到句子级时间戳，否则整段只当一句
    )
    # funasr 返回结构：res[0]["sentence_info"] 含 timestamp / text
    sentences = []
    if res and "sentence_info" in res[0]:
        for item in res[0]["sentence_info"]:
            ts = item.get("timestamp", [])
            if not ts:
                continue
            start = ts[0][0] / 1000.0
            end = ts[-1][1] / 1000.0
            text = item.get("text", "").strip()
            if text:
                sentences.append({"start": start, "end": end, "text": text})
    elif res and "text" in res[0]:
        # 退化情况：没有时间戳，整体当作一段
        sentences.append({"start": 0.0, "end": 0.0, "text": res[0]["text"].strip()})
    print(f"      转写出 {len(sentences)} 句")
    return sentences


def write_srt(sentences, srt_path: str) -> None:
    def fmt(sec):
        ms = int((sec - int(sec)) * 1000)
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = int(sec % 60)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    with open(srt_path, "w", encoding="utf-8") as f:
        for i, s in enumerate(sentences, 1):
            f.write(f"{i}\n{fmt(s['start'])} --> {fmt(s['end'])}\n{s['text']}\n\n")


# ----------------------------------------------------------------------------
# 步骤 3：切块 + 送 DeepSeek 找高光
# ----------------------------------------------------------------------------
def chunk_sentences(sentences, max_chars: int = 1500):
    """把句子聚合成带累计时间戳的文本块，便于 LLM 理解上下文。"""
    chunks = []
    buf = []
    buf_chars = 0
    for s in sentences:
        line = f"[{sec_to_ts(s['start'])}] {s['text']}"
        if buf_chars + len(line) > max_chars and buf:
            chunks.append("\n".join(buf))
            buf = []
            buf_chars = 0
        buf.append(line)
        buf_chars += len(line)
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def find_highlights(chunks, user_intent: str, max_clips: int):
    """调用 DeepSeek，返回 [{start, end, title, reason}]（秒）。"""
    api_key = os.environ.get("DEEPSEEK_API_KEY", "")
    if not api_key:
        raise SystemExit("缺少 DEEPSEEK_API_KEY：请用环境变量提供，或在脚本同目录放一个 .env 写入 DEEPSEEK_API_KEY=xxx")

    from openai import OpenAI

    client = OpenAI(api_key=api_key, base_url=DEEPSEEK_BASE_URL)

    transcript = "\n\n".join(
        f"=== 片段 {i+1} ===\n{c}" for i, c in enumerate(chunks)
    )
    intent_line = f"用户重点关注：{user_intent}。" if user_intent else "挑选整体最精彩的内容。"

    system_prompt = (
        "你是一个短视频切片专家，擅长从直播/口播录像的转写文本里挑出最适合做成"
        "短视频的高光时刻。高光包括：强观点、干货、情绪高潮、互动爆点、带货转化节点、"
        "争议或反转、金句等。请严格只输出 JSON，不要任何解释。"
    )
    user_prompt = f"""下面是带时间戳([MM:SS])的直播转写文本。{intent_line}

请挑出最多 {max_clips} 个高光时刻，每个片段时长建议在 30 秒到 3 分钟之间，
相邻内容不要重复。输出严格的 JSON 数组，元素格式：
[
  {{"start": "MM:SS", "end": "MM:SS", "title": "给这段起的短视频标题(中文,15字内)", "reason": "为什么剪这段(一句话)"}}
]

转写文本：
{transcript}
"""

    print("[3/4] 调用 DeepSeek 分析高光…")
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
    # 容错：去掉可能的 ```json 代码围栏
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.S)
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        # 再尝试抽取数组
        m = re.search(r"\[.*\]", content, flags=re.S)
        data = json.loads(m.group(0)) if m else []
    highlights = data.get("highlights", data) if isinstance(data, dict) else data
    # 归一化时间
    out = []
    for h in highlights:
        try:
            out.append({
                "start": ts_to_sec(h["start"]),
                "end": ts_to_sec(h["end"]),
                "title": h.get("title", ""),
                "reason": h.get("reason", ""),
            })
        except (KeyError, ValueError):
            continue
    print(f"      DeepSeek 选出 {len(out)} 个高光")
    return out


# ----------------------------------------------------------------------------
# 步骤 4：切片
# ----------------------------------------------------------------------------
def cut_clips(video_path: str, ffmpeg: str, highlights, out_dir: str,
              burn_sub: bool, srt_path: str) -> list:
    clips_dir = Path(out_dir) / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, h in enumerate(highlights, 1):
        start = max(0.0, h["start"])
        end = h["end"]
        dur = end - start
        if dur < 5:
            continue
        safe_title = re.sub(r"[\\/:*?\"<>|]", "_", h.get("title", f"clip{i}"))[:30]
        out_path = clips_dir / f"clip_{i:03d}_{safe_title}.mp4"
        cmd = [ffmpeg, "-y", "-i", video_path, "-ss", f"{start:.3f}", "-to", f"{end:.3f}"]
        if burn_sub:
            # 需要带 libass 的 ffmpeg；用简体中文默认字体
            cmd += ["-vf", f"subtitles='{srt_path}':force_style='FontSize=18'",
                    "-c:a", "copy"]
        else:
            cmd += ["-c", "copy"]
        cmd.append(str(out_path))
        print(f"      切片 {i}: {sec_to_ts(start)}~{sec_to_ts(end)} 「{h.get('title','')}」")
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            paths.append(str(out_path))
        except subprocess.CalledProcessError:
            print(f"      ⚠️ 切片 {i} 失败，跳过")
    return paths


def write_summary(out_dir: str, highlights, clip_paths: list) -> None:
    md = Path(out_dir) / "highlights_summary.md"
    lines = ["# 直播切片高光汇总\n", f"生成时间：{datetime.now():%Y-%m-%d %H:%M}\n"]
    for i, (h, p) in enumerate(zip(highlights, clip_paths), 1):
        lines.append(f"## {i}. {h.get('title','')}")
        lines.append(f"- 时间段：{sec_to_ts(h['start'])} ~ {sec_to_ts(h['end'])}")
        lines.append(f"- 理由：{h.get('reason','')}")
        lines.append(f"- 文件：{Path(p).name}\n")
    md.write_text("\n".join(lines), encoding="utf-8")


# ----------------------------------------------------------------------------
# 手动模式：直接读取用户指定的时间段
# ----------------------------------------------------------------------------
def load_manual_clips(path) -> list:
    """从 JSON 文件读取手动指定的时间段，归一化为 [{start, end, title, reason}](秒)。
    每个元素：{"start": "MM:SS" 或 秒数, "end": ..., "title": "可选标题"}
    顶层可以是数组，或 {"clips": [...]} / {"highlights": [...]}。
    """
    p = Path(path)
    if not p.exists():
        print(f"⚠️ 找不到 clips 文件：{path}")
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"⚠️ 解析 clips 文件失败：{e}")
        return []
    if isinstance(raw, dict):
        raw = raw.get("clips", raw.get("highlights", []))
    if not isinstance(raw, list):
        print("⚠️ clips 文件顶层应为数组或含 clips/highlights 字段的对象")
        return []
    out = []
    for item in raw:
        try:
            start = ts_to_sec(item["start"])
            end = ts_to_sec(item["end"])
        except (KeyError, ValueError, TypeError):
            continue
        if end - start < 1:
            continue
        out.append({
            "start": start,
            "end": end,
            "title": str(item.get("title", "")),
            "reason": str(item.get("reason", "手动指定")),
        })
    print(f"已读取手动切片清单：{len(out)} 段")
    return out


def export_highlights_json(out_dir, highlights) -> None:
    """导出机器可读清单（MM:SS 时间点），便于人工微调后用 --clips 重切。"""
    data = [{"start": sec_to_ts(h["start"]), "end": sec_to_ts(h["end"]),
             "title": h.get("title", ""), "reason": h.get("reason", "")}
            for h in highlights]
    Path(out_dir, "highlights.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="直播录屏自动切片")
    ap.add_argument("video", help="本地视频文件路径")
    ap.add_argument("--out", default="output", help="输出目录")
    ap.add_argument("--ffmpeg", default="ffmpeg", help="ffmpeg 可执行文件路径")
    ap.add_argument("--intent", default="", help="重点关注的内容类型，如：带货讲解")
    ap.add_argument("--max-clips", type=int, default=8, help="最多切几个片段")
    ap.add_argument("--burn-sub", action="store_true", help="烧录字幕到视频")
    ap.add_argument("--env-file", default=None, help="指定 .env 文件路径（含 DEEPSEEK_API_KEY）")
    ap.add_argument("--clips", default=None, help="手动模式：指定时间段 JSON 文件，跳过 AI 识别直接切片")
    args = ap.parse_args()

    if args.env_file:
        # 显式让 --env-file 优先于同目录 .env 中已有的同名变量
        for _k in ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL"):
            os.environ.pop(_k, None)
        load_env_file(args.env_file)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_audio = str(out_dir / "audio_tmp.wav")
    srt_path = str(out_dir / "transcript.srt")

    if args.clips:
        # 手动模式：跳过 ASR 与 DeepSeek，直接按用户给的时间段切片
        highlights = load_manual_clips(args.clips)
        if not highlights:
            print("手动切片清单为空或无有效时间段，退出。")
            return
        clip_paths = cut_clips(args.video, args.ffmpeg, highlights, str(out_dir),
                               args.burn_sub, srt_path)
        write_summary(str(out_dir), highlights, clip_paths)
        print("\n[手动模式] 完成！输出目录：", out_dir.resolve())
        print("  - clips/      切片视频")
        print("  - highlights_summary.md  切片清单")
        return

    extract_audio(args.video, args.ffmpeg, tmp_audio)
    sentences = transcribe(tmp_audio)
    write_srt(sentences, srt_path)
    chunks = chunk_sentences(sentences)
    highlights = find_highlights(chunks, args.intent, args.max_clips)
    if not highlights:
        print("未选出任何高光，退出。")
        return
    clip_paths = cut_clips(args.video, args.ffmpeg, highlights, str(out_dir),
                           args.burn_sub, srt_path)
    write_summary(str(out_dir), highlights, clip_paths)
    export_highlights_json(str(out_dir), highlights)

    print("\n[4/4] 完成！输出目录：", out_dir.resolve())
    print("  - clips/      切片视频")
    print("  - transcript.srt  全文字幕")
    print("  - highlights_summary.md  高光汇总")
    print("  - highlights.json  机器可读清单（改时间点后用 --clips 重切）")


if __name__ == "__main__":
    main()
