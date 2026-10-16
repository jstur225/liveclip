#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Run an isolated SenseVoice / SeACo / Fun-ASR-Nano comparison.

This script deliberately does not import workflow/job modules and refuses to
write under jobs/.  It extracts a bounded audio sample, runs both local models,
and writes raw outputs plus a time-bucketed Markdown comparison under out/.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FFMPEG = ROOT / "ffmpeg" / "bin" / "ffmpeg.exe"
MODEL_CACHE = Path(os.environ.get(
    "MODELSCOPE_CACHE", Path.home() / ".cache" / "modelscope")) / "models"
MODEL_PATHS = {
    "sensevoice": MODEL_CACHE / "iic--SenseVoiceSmall" / "snapshots" / "master",
    "seaco": MODEL_CACHE / (
        "iic--speech_seaco_paraformer_large_asr_nat-zh-cn-16k-"
        "common-vocab8404-pytorch") / "snapshots" / "master",
    # Keep the experimental Nano checkpoint inside out/ so the production
    # model cache and pipeline configuration remain untouched.
    "nano": ROOT / "out" / "asr-models" / "Fun-ASR-Nano-2512",
    "vad": MODEL_CACHE / (
        "iic--speech_fsmn_vad_zh-cn-16k-common-pytorch") / "snapshots" / "master",
    "punc": MODEL_CACHE / (
        "iic--punc_ct-transformer_cn-en-common-vocab471067-large") / "snapshots" / "master",
}
DEFAULT_HOTWORDS = [
    "法达推运", "法达大运", "占星", "占星师", "星盘", "星座", "塔罗",
    "宫位", "行星", "太阳", "月亮", "上升", "金星", "技法",
    "华语世界", "JP摩根", "摩根",
]
TAG_RE = re.compile(r"<\|[^|]+\|>")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "tolist"):
        return _jsonable(value.tolist())
    return str(value)


def _require_model(name: str) -> Path:
    path = MODEL_PATHS[name]
    if not (path / "config.yaml").is_file() or not (path / "model.pt").is_file():
        raise SystemExit(f"旁路评测缺少完整本地模型 {name}: {path}")
    return path


def _safe_output(raw: str) -> Path:
    output = Path(raw).expanduser().resolve()
    jobs = (ROOT / "jobs").resolve()
    if output == jobs or jobs in output.parents:
        raise SystemExit("旁路评测禁止写入 jobs/ 或任何生产批次目录")
    output.mkdir(parents=True, exist_ok=True)
    return output


def _file_identity(path: Path) -> dict:
    stat = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        head = handle.read(1024 * 1024)
        digest.update(head)
        if stat.st_size > 1024 * 1024:
            handle.seek(max(0, stat.st_size - 1024 * 1024))
            digest.update(handle.read(1024 * 1024))
    return {
        "path": str(path),
        "sizeBytes": stat.st_size,
        "modifiedNs": stat.st_mtime_ns,
        "edgeSha256": digest.hexdigest(),
    }


def extract_audio(video: Path, output: Path, start: float, duration: float,
                  ffmpeg: Path) -> None:
    command = [
        str(ffmpeg), "-y", "-loglevel", "error",
        "-ss", str(start), "-i", str(video), "-t", str(duration),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        str(output),
    ]
    subprocess.run(command, check=True)


def run_model(name: str, audio: Path, hotwords: list[str]) -> tuple[list, float]:
    from funasr import AutoModel

    model_path = _require_model(name)
    started = time.perf_counter()
    model_kwargs = dict(
        model=str(model_path),
        vad_model=str(_require_model("vad")),
        vad_kwargs={"max_single_segment_time": 30000},
        trust_remote_code=True,
        disable_update=True,
        device="cpu",
    )
    # Nano outputs punctuation natively.  Adding CT-punc changes its surface
    # text and can also interfere with the model's own aligned timestamps.
    if name != "nano":
        model_kwargs["punc_model"] = str(_require_model("punc"))
    model = AutoModel(**model_kwargs)
    kwargs = {
        "input": str(audio),
        "cache": {},
        "sentence_timestamp": True,
        "output_timestamp": True,
        "return_time_stamps": True,
        "disable_pbar": True,
    }
    if name == "sensevoice":
        kwargs["batch_size_s"] = 60
        kwargs.update({"language": "zh", "use_itn": True})
    elif name == "seaco":
        kwargs["batch_size_s"] = 60
        if hotwords:
            kwargs["hotword"] = " ".join(hotwords)
    else:
        kwargs.update({
            "batch_size": 1,
            "hotwords": hotwords,
            "language": "zh",
            "itn": True,
        })
    result = model.generate(**kwargs)
    elapsed = time.perf_counter() - started
    del model
    gc.collect()
    return _jsonable(result), elapsed


def _clean_text(text: Any) -> str:
    return re.sub(r"\s+", " ", TAG_RE.sub("", str(text or ""))).strip()


def normalize_segments(raw: list, source_offset_ms: int) -> list[dict]:
    segments = []
    for item in raw or []:
        sentence_info = item.get("sentence_info") or []
        if sentence_info:
            for sentence in sentence_info:
                text = _clean_text(
                    sentence.get("text") or sentence.get("sentence"))
                if not text:
                    continue
                timestamps = sentence.get("timestamp") or []
                start = sentence.get("start")
                end = sentence.get("end")
                if start is None and timestamps:
                    start = timestamps[0][0]
                if end is None and timestamps:
                    end = timestamps[-1][1]
                segments.append({
                    "startMs": source_offset_ms + int(start or 0),
                    "endMs": source_offset_ms + int(end or start or 0),
                    "text": text,
                })
            continue
        # Fun-ASR-Nano returns its own punctuation plus aligned token dicts,
        # but intentionally has no external-punctuation sentence_info.  Keep
        # each aligned token as a tiny segment so time buckets remain honest.
        native_timestamps = item.get("timestamps") or []
        if native_timestamps and isinstance(native_timestamps[0], dict):
            for token_info in native_timestamps:
                token = str(token_info.get("token") or "")
                if not token:
                    continue
                start = float(token_info.get("start_time") or 0) * 1000
                end = float(token_info.get("end_time") or start / 1000) * 1000
                segments.append({
                    "startMs": source_offset_ms + int(round(start)),
                    "endMs": source_offset_ms + int(round(end)),
                    "text": token,
                })
            continue
        text = _clean_text(item.get("text"))
        if not text:
            continue
        timestamps = item.get("timestamp") or []
        start = timestamps[0][0] if timestamps else 0
        end = timestamps[-1][1] if timestamps else start
        segments.append({
            "startMs": source_offset_ms + int(start),
            "endMs": source_offset_ms + int(end),
            "text": text,
        })
    return segments


def load_reference(path: Path | None, start_ms: int, end_ms: int) -> list[dict]:
    if path is None:
        return []
    rows = json.loads(path.read_text(encoding="utf-8"))
    segments = []
    for row in rows:
        row_start = int(round(float(row["start"]) * 1000))
        row_end = int(round(float(row["end"]) * 1000))
        if row_end <= start_ms or row_start >= end_ms:
            continue
        segments.append({
            "startMs": row_start,
            "endMs": row_end,
            "text": str(row.get("text") or ""),
        })
    return segments


def _clock(ms: int) -> str:
    seconds = max(0, ms // 1000)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def bucket_text(segments: list[dict], start_ms: int, end_ms: int,
                bucket_ms: int) -> list[str]:
    buckets = ["" for _ in range(max(1, (end_ms - start_ms + bucket_ms - 1) // bucket_ms))]
    grouped = [[] for _ in buckets]
    for item in segments:
        midpoint = (int(item["startMs"]) + int(item["endMs"])) // 2
        index = min(
            len(buckets) - 1,
            max(0, (midpoint - start_ms) // bucket_ms),
        )
        grouped[index].append(item["text"])
    return ["".join(items) for items in grouped]


def term_counts(segments: list[dict], terms: list[str]) -> dict[str, int]:
    text = "".join(item["text"] for item in segments)
    return {term: text.count(term) for term in terms}


def write_report(output: Path, metadata: dict, arms: dict[str, list[dict]],
                 hotwords: list[str], bucket_seconds: int) -> None:
    start_ms = int(round(metadata["sample"]["startSeconds"] * 1000))
    end_ms = start_ms + int(round(metadata["sample"]["durationSeconds"] * 1000))
    bucket_ms = bucket_seconds * 1000
    bucketed = {
        name: bucket_text(rows, start_ms, end_ms, bucket_ms)
        for name, rows in arms.items()
    }
    term_table = {
        name: term_counts(rows, hotwords)
        for name, rows in arms.items()
    }
    _write_json(output / "comparison.json", {
        "metadata": metadata,
        "segments": arms,
        "termCounts": term_table,
    })

    names = list(arms)
    lines = [
        "# ASR 旁路对比",
        "",
        f"- 素材：`{metadata['source']['path']}`",
        f"- 区间：{_clock(start_ms)}–{_clock(end_ms)}",
        f"- 旁路目录：`{output}`",
        "- 生产 manifest / transcript：旁路脚本不写回、不触发 workflow",
        "- 注意：reference 是历史 SenseVoice 原始稿，不是人工金标准。",
        ("- 模型热词注入：开启。" if metadata.get("modelHotwords") else
         "- 模型热词注入：关闭；专名/术语只统计，不参与提示模型。"),
        "",
        "## 评估口径",
        "",
        "- 主评估只看普通语义错误：普通词误识别、漏句、无中生有、重复和语义反转。",
        "- 人名、机构名、品牌名、外文名、地名和领域术语单独记录，不计入主评估。",
        "- 热词命中率只用于观察专名能力，不用于判定哪一个模型的普通语义更好。",
        "- 时间桶只是排版工具；相邻时间桶之间的续句或断句不算识别错误。",
        "- 模型之间文字不同不等于模型出错；普通语义错误必须回听原音确认。",
        "",
        "## 运行耗时",
        "",
        "| 模型 | 秒 | 实时倍率 |",
        "|---|---:|---:|",
    ]
    for name, elapsed in metadata["elapsedSeconds"].items():
        speed = metadata["sample"]["durationSeconds"] / max(elapsed, 0.001)
        lines.append(f"| {name} | {elapsed:.2f} | {speed:.2f}x |")

    guards = metadata.get("productionGuards") or {}
    if guards:
        changed = guards.get("changed") or []
        lines += [
            "",
            "## 生产文件守卫",
            "",
            ("- 评测期间未检测到生产文件变化。" if not changed else
             "- 评测期间检测到外部生产文件变化；旁路脚本未写入这些路径。"),
        ]
        lines += [f"- `{path}`" for path in changed]

    lines += ["", "## 专名/术语观察（不计主评分）", "", "| 术语 | " + " | ".join(names) + " |",
              "|---|" + "---:|" * len(names)]
    for term in hotwords:
        lines.append(
            f"| {term} | " + " | ".join(
                str(term_table[name][term]) for name in names) + " |")

    lines += ["", "## 时间桶逐段对照", ""]
    header = "| 时间 | " + " | ".join(names) + " |"
    lines += [header, "|---|" + "---|" * len(names)]
    bucket_count = max(len(items) for items in bucketed.values())
    for index in range(bucket_count):
        left = start_ms + index * bucket_ms
        right = min(end_ms, left + bucket_ms)
        cells = []
        for name in names:
            text = bucketed[name][index] if index < len(bucketed[name]) else ""
            cells.append(text.replace("|", "\\|").replace("\n", " "))
        lines.append(
            f"| {_clock(left)}–{_clock(right)} | " + " | ".join(cells) + " |")
    (output / "comparison.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="隔离运行 SenseVoice / SeACo / Fun-ASR-Nano 旁路对比")
    parser.add_argument("--video", required=True)
    parser.add_argument("--start", type=float, required=True)
    parser.add_argument("--duration", type=float, default=180.0)
    parser.add_argument("--output", required=True)
    parser.add_argument("--reference")
    parser.add_argument("--hotword", action="append", dest="hotwords")
    parser.add_argument(
        "--no-hotwords", action="store_true",
        help="关闭 SeACo/Nano 的热词注入；仍统计默认术语，但只评普通语义")
    parser.add_argument("--bucket-seconds", type=int, default=15)
    parser.add_argument("--ffmpeg", default=str(DEFAULT_FFMPEG))
    parser.add_argument(
        "--guard", action="append", dest="guards",
        help="只读监测生产文件；评测前后记录身份，绝不写入")
    args = parser.parse_args()

    video = Path(args.video).expanduser().resolve(strict=True)
    ffmpeg = Path(args.ffmpeg).expanduser().resolve(strict=True)
    # FunASR probes `ffmpeg -version` during import.  Because this repository
    # also contains a directory named `ffmpeg`, Windows may try to execute the
    # directory from cwd and fail with WinError 5.  Scope the executable path to
    # this sidecar process only; do not alter system or production settings.
    os.environ["PATH"] = str(ffmpeg.parent) + os.pathsep + os.environ.get("PATH", "")
    output = _safe_output(args.output)
    reference = Path(args.reference).expanduser().resolve(strict=True) if args.reference else None
    guard_paths = [
        Path(value).expanduser().resolve(strict=True)
        for value in (args.guards or [])
    ]
    guards_before = {str(path): _file_identity(path) for path in guard_paths}
    evaluation_terms = args.hotwords or DEFAULT_HOTWORDS
    model_hotwords = [] if args.no_hotwords else evaluation_terms
    audio = output / "sample.wav"
    extract_audio(video, audio, args.start, args.duration, ffmpeg)

    metadata = {
        "version": 1,
        "mode": "isolated_sidecar_no_workflow_writeback",
        "source": _file_identity(video),
        "sample": {"startSeconds": args.start, "durationSeconds": args.duration},
        "audio": _file_identity(audio),
        "models": {name: str(_require_model(name)) for name in MODEL_PATHS},
        "evaluationTerms": evaluation_terms,
        "modelHotwords": model_hotwords,
        "elapsedSeconds": {},
        "runtime": {"python": sys.version, "device": "cpu"},
        "productionGuards": {
            "before": guards_before,
            "after": {},
            "changed": [],
        },
    }
    arms = {
        "reference": load_reference(
            reference, int(args.start * 1000), int((args.start + args.duration) * 1000)),
    }
    for name in ("sensevoice", "seaco", "nano"):
        print(f"[旁路] 运行 {name}…", flush=True)
        raw, elapsed = run_model(name, audio, model_hotwords)
        metadata["elapsedSeconds"][name] = elapsed
        _write_json(output / f"{name}-raw.json", raw)
        arms[name] = normalize_segments(raw, int(round(args.start * 1000)))
        _write_json(output / f"{name}-segments.json", arms[name])
        print(f"[旁路] {name} 完成：{elapsed:.2f}s，{len(arms[name])} 段", flush=True)

    if not arms["reference"]:
        arms.pop("reference")
    guards_after = {str(path): _file_identity(path) for path in guard_paths}
    metadata["productionGuards"]["after"] = guards_after
    metadata["productionGuards"]["changed"] = [
        path for path in guards_before
        if guards_before[path] != guards_after[path]
    ]
    write_report(output, metadata, arms, evaluation_terms, args.bucket_seconds)
    _write_json(output / "run-metadata.json", metadata)
    print(f"[完成] 对比报告：{output / 'comparison.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
