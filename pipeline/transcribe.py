#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""转录环节：抽音频 → faster-whisper 转写 → 产出 semantic-source / transcript / 审阅稿。

用法：
  python -m pipeline.transcribe <视频路径> --job auto [--audio-limit 90]
  python -m pipeline.transcribe <视频路径> --job b20260807_141530_3f2a --skip-asr
"""
import argparse
import json
import sys
from pathlib import Path

from .config import MODEL_DIR, FFMPEG_BIN, ensure_utf8_stdout
from .core.job import (create_job, job_dir, read_manifest,
                       advance_stage)
from .core.utils import is_punct, ms_to_clock, write_json, run_cmd


def write_transcript_json(utterances, path: str) -> None:
    rows = [{
        "start": u["start_time"] / 1000.0,
        "end": u["end_time"] / 1000.0,
        "text": u["text"],
    } for u in utterances]
    Path(path).write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def extract_audio(video: str, ffmpeg: str, audio: str, limit: int = None) -> None:
    cmd = [ffmpeg, "-y", "-i", video]
    if limit:
        cmd += ["-t", str(limit)]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-f", "wav", audio]
    print(f"[1] 抽取音频 → {audio}" + (f"（仅前 {limit}s，用于快速验证）" if limit else ""))
    run_cmd(cmd)


def transcribe(audio: str, progress_cb=None) -> list:
    """返回 newcut 格式的 utterances 列表（含 words 词级时间戳）。

    引擎：faster-whisper（ctranslate2 本地模型目录，默认 models/faster-whisper-large-v3-turbo）。
    faster-whisper 的 words 是整词/子词，这里拆成单字符并按字数线性分摊时间戳，
    保持 words 与「非标点字符」1:1 对齐（correct_transcript 的纠错映射依赖此约束）。
    progress_cb(pct): 每 50 段回调一次转写进度（飞书批次表镜像用，未配置时静默）。
    """
    print("[2] faster-whisper 中文转写（首次加载模型请稍候）…")
    from faster_whisper import WhisperModel

    model = WhisperModel(str(MODEL_DIR), device="cpu", compute_type="int8", num_workers=4)
    segments, info = model.transcribe(
        audio,
        language="zh",
        word_timestamps=True,
        vad_filter=True,
        initial_prompt="以下是普通话的句子。",
    )
    total_dur = max(float(info.duration or 0), 1.0)

    utterances = []
    n_seg = 0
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
        n_seg += 1
        if progress_cb and n_seg % 50 == 0:
            progress_cb(min(99, int(seg.end / total_dur * 100)))
    if progress_cb:
        progress_cb(100)
    print(f"      转写出 {len(utterances)} 句，含词级时间戳")
    return utterances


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


def main() -> int:
    ensure_utf8_stdout()
    ap = argparse.ArgumentParser(description="转录环节（faster-whisper）")
    ap.add_argument("video", help="源视频路径")
    ap.add_argument("--job", default="auto", help="batch-id（auto=新建批次）")
    ap.add_argument("--audio-limit", type=int, default=None, help="只转写前 N 秒（快速验证）")
    ap.add_argument("--skip-asr", action="store_true",
                    help="跳过 ASR，复用 jobs/<id>/semantic-source.json 并补写其余产物")
    args = ap.parse_args()

    if args.job == "auto":
        manifest = create_job(args.video)
        batch_id = manifest["batchId"]
        print(f"[0] 新建批次 {batch_id}")
    else:
        batch_id = args.job
        read_manifest(batch_id)
        print(f"[0] 续跑批次 {batch_id}")

    d = job_dir(batch_id)
    source_path = d / "semantic-source.json"

    if args.skip_asr:
        print("[1-2] 跳过 ASR，读取已有语义源：", source_path)
        utterances = json.loads(
            source_path.read_text(encoding="utf-8"))["result"]["utterances"]
    else:
        wav = d / "audio_tmp.wav"
        try:
            extract_audio(args.video, str(FFMPEG_BIN), str(wav), args.audio_limit)

            def _mirror(pct: int) -> None:
                # 飞书批次进度表镜像（远程看进度）；未配置/失败静默不打断转写
                try:
                    from .feishu_sync import cmd_mirror
                    cmd_mirror(batch_id, progress=f"转写 {pct}%")
                except Exception:
                    pass

            utterances = transcribe(str(wav), progress_cb=_mirror)
        finally:
            if wav.exists():
                wav.unlink(missing_ok=True)

        write_json(source_path, build_semantic_source(utterances))
        write_transcript_json(utterances, str(d / "transcript.json"))

    dur_ms = max((u["end_time"] for u in utterances), default=0)
    write_review_md(utterances, Path(args.video).name, dur_ms, str(d / "语义审阅稿.md"))
    advance_stage(batch_id, "transcribed", artifacts={
        "semanticSource": "semantic-source.json",
        "transcript": "transcript.json",
        "review": "语义审阅稿.md",
        "utterances": len(utterances),
        "durationMs": dur_ms,
    })
    try:
        from .feishu_sync import cmd_mirror
        cmd_mirror(batch_id)
    except Exception:
        pass
    print(f"[完成] {batch_id}：{len(utterances)} 句，时长 {ms_to_clock(dur_ms)}")
    print(f"      产物：{d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
