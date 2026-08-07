# 验证 faster-whisper 时间戳是否还漂移
# 步骤: 用 ffmpeg 按真实样本位置抽出源片 3300-3400s(窗口起点=真实3300s)，
#       用 faster-whisper 词级时间戳识别，找"人生的底色"落在窗口内第几秒。
# 预期: 真实3354s => 窗口内约 54s。若落点≈54s 说明时间戳准; 若落点≈正文字幕旧的 3250-3300 差值则说明仍飘。
import subprocess, os, sys

SR = 16000
FF = "./ffmpeg/bin/ffmpeg.exe"
SRC = "D:/ai/自动剪辑/7.30杭州留下沙龙(2)-2026-07-30_15_33_44.mp4"
WIN_START = 3300.0   # 真实秒
WIN_DUR = 100.0
WAV = "_whisper_probe.wav"

print("[1] 抽真实 %d-%ds 音频(样本级精确)..." % (int(WIN_START), int(WIN_START+WIN_DUR)))
subprocess.run([FF, "-y", "-ss", "%.3f" % WIN_START, "-i", SRC, "-t", "%.3f" % WIN_DUR,
                "-vn", "-ac", "1", "-ar", str(SR), "-f", "wav", WAV],
               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

print("[2] faster-whisper 识别(词级时间戳)...")
from faster_whisper import WhisperModel
MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "faster-whisper-large-v3")
model = WhisperModel(MODEL_DIR, device="cpu", compute_type="int8", num_workers=4)
segments, info = model.transcribe(WAV, language="zh", word_timestamps=True, vad_filter=True)
hits = []
for seg in segments:
    for w in (seg.words or []):
        if "人生" in w.word and ("底色" in w.word or "苦" in w.word):
            hits.append((w.start, w.word))
    # 也检查整句
    if "人生的底色" in seg.text or "人生底色" in seg.text:
        print("  整句命中 @窗口内 %.1fs : %s" % (seg.start, seg.text.strip()[:60]))
if hits:
    for t, wd in hits:
        print("  词命中 @窗口内 %.1fs : %s  => 真实约 %.1fs" % (t, wd, WIN_START + t))
else:
    print("  未直接命中关键词，打印前若干句供人工核对:")
    # 重新跑一次拿文本概览
    segs2, _ = model.transcribe(WAV, language="zh", vad_filter=True)
    for i, s in enumerate(segs2):
        if i > 8:
            break
        print("    [%.1f-%.1f] %s" % (s.start, s.end, s.text.strip()[:50]))
print("[完成] 期望窗口内落点≈54s(=真实3354s)。若明显偏离说明仍漂移。")
