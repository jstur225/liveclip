# 交叉验证 faster-whisper 时间戳（漂移最严重的 ~4024s 局部凸起区域）
# 窗口 3950-4060s(起点=真实3950s)。预期: "参加一个简单的活动"≈窗口内24s(真实3974s)，
#       "记得住"≈窗口内28-31s(真实3978-3981s)。同时计时估算全片转写耗时。
import subprocess, os, time

SR = 16000
FF = "./ffmpeg/bin/ffmpeg.exe"
SRC = "D:/ai/自动剪辑/7.30杭州留下沙龙(2)-2026-07-30_15_33_44.mp4"
WIN_START = 3950.0
WIN_DUR = 110.0
WAV = "_whisper_probe2.wav"

print("[1] 抽真实 %d-%ds 音频(样本级精确)..." % (int(WIN_START), int(WIN_START + WIN_DUR)), flush=True)
subprocess.run([FF, "-y", "-ss", "%.3f" % WIN_START, "-i", SRC, "-t", "%.3f" % WIN_DUR,
                "-vn", "-ac", "1", "-ar", str(SR), "-f", "wav", WAV],
               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

print("[2] faster-whisper 识别(词级时间戳)...", flush=True)
from faster_whisper import WhisperModel
MODEL_DIR = os.environ.get("WHISPER_MODEL_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "models", "faster-whisper-large-v3")
t0 = time.time()
model = WhisperModel(MODEL_DIR, device="cpu", compute_type="int8", num_workers=4)
print("    模型加载 %.1fs" % (time.time() - t0), flush=True)
t1 = time.time()
segments, _ = model.transcribe(WAV, language="zh", word_timestamps=True, vad_filter=True)
for seg in segments:
    if "活动" in seg.text or "记得住" in seg.text or "记不住" in seg.text:
        print("  [%.1f-%.1f] %s" % (seg.start, seg.end, seg.text.strip()[:60]), flush=True)
print("[3] 转写 %.0fs 音频耗时 %.1fs" % (WIN_DUR, time.time() - t1), flush=True)
print("[完成] 期望: '简单的活动'≈24s, '记得住'≈28-31s(窗口内)")
