#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""成片字幕对齐 QC：抽音频 → faster-whisper 重识别 → 字幕 bigram 覆盖率。

用法：python _score_fw.py <out目录> [--model <faster-whisper 目录>]
判据：字幕重叠率（字幕 bigram 能被重识别覆盖的比例）>= 60% 视为合格。
"""
import argparse
import glob
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from pipeline.config import FFMPEG_BIN, MODEL_DIR  # noqa: E402


def bigrams(s):
    s = re.sub(r"[^一-鿿]", "", s)
    return set(s[i:i + 2] for i in range(len(s) - 1))


def ass_text(path):
    out = []
    for ln in open(path, encoding="utf-8").read().splitlines():
        if ln.startswith("Dialogue:"):
            parts = ln.split(",")
            t = ",".join(parts[9:])
            t = re.sub(r"\{.*?\}", "", t).replace("\\N", " ")
            out.append(t)
    return "。".join(out)


def main():
    ap = argparse.ArgumentParser(description="成片字幕对齐 QC")
    ap.add_argument("out_dir", help="渲染输出目录（含 *.mp4 与 subtitles/）")
    ap.add_argument("--model", default=str(MODEL_DIR))
    args = ap.parse_args()

    from faster_whisper import WhisperModel
    model = WhisperModel(args.model, device="cpu", compute_type="int8", num_workers=4)

    mp4s = sorted(glob.glob(os.path.join(args.out_dir, "*.mp4")))
    if not mp4s:
        print("没有找到 mp4")
        return 1
    fails, ok = [], 0
    for mp4 in mp4s:
        base = os.path.splitext(os.path.basename(mp4))[0]
        idx = re.match(r"(\d+)", base).group(1)
        assp = os.path.join(args.out_dir, "subtitles", idx + ".ass")
        wav = os.path.join(args.out_dir, "_qc_" + base + ".wav")
        subprocess.run(
            [FFMPEG_BIN, "-y", "-i", mp4, "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", wav],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        segs, _ = model.transcribe(wav, language="zh", vad_filter=True,
                                   initial_prompt="以下是普通话的句子。")
        asr = "".join(s.text for s in segs)
        os.remove(wav)
        sub_txt = ass_text(assp)
        bs, ba = bigrams(sub_txt), bigrams(asr)
        covered = len(bs & ba) / max(1, len(bs))
        tag = "OK" if covered >= 0.60 else "!! 低于 60%"
        if covered >= 0.60:
            ok += 1
        else:
            fails.append((base, covered))
        print(f"{base}: 字幕重叠率={covered * 100:.0f}%  {tag}")
    print(f"--- {ok}/{len(mp4s)} 合格" + ("  FAIL:" + ",".join(f"{b}({c:.0%})" for b, c in fails) if fails else ""))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
