---
name: transcribe
description: faster-whisper 转录操作手册（模型、参数、词级时间戳拆分规则、常见失败）。转录 agent 用。
---

# faster-whisper 转录手册

## 模型与参数

- 模型目录：`models/faster-whisper-small`（ctranslate2 格式：model.bin / config.json / tokenizer.json / vocabulary.txt）
- 加载：`WhisperModel(dir, device="cpu", compute_type="int8", num_workers=4)`
- 转写：`model.transcribe(audio, language="zh", word_timestamps=True, vad_filter=True, initial_prompt="以下是普通话的句子。")`
- 音频：16kHz 单声道 wav（`ffmpeg -vn -ac 1 -ar 16000`）

## 为什么选 small 而不是 large-v3

DeepSeek 纠错环节兜文字质量，small 在 CPU 上 ~3.8x 实时（83 分钟 ≈ 22 分钟），large-v3 只有 ~1.1x 且模型 2.9GB。需要高质量时可用 `WHISPER_MODEL_DIR` 换 `pengzhendong/faster-whisper-large-v3`（ModelScope）。

## 词级时间戳拆分（关键契约）

faster-whisper 的 `seg.words` 是整词/子词（多字符）；下游纠错要求 **words 与非标点字符 1:1**。规则：
1. 每个 word 的字符串剥掉标点 → 剩余字符逐个拆开
2. 该词的时间戳按字符数**线性分摊**到每个字符（毫秒）
3. 兜底：整句字符数与分词结果对不上（偶发缺词）→ 按整句均匀分摊
4. `utterances` 结构：`{"start_time"ms, "end_time"ms, "text", "words":[{"text"单字符,"start_time","end_time"}]}`

## 时间戳可信度

faster-whisper 词级时间戳基准准确（已用 FunASR 短窗地面真值验证 <0.3s 误差；旧 FunASR 长视频非线性漂移最多 +174s，这正是换引擎的原因）。**不需要任何漂移校正。**

## 常见失败

| 现象 | 处理 |
|---|---|
| 模型加载失败 | models/ 目录损坏或缺失；从 ModelScope 重下 `pengzhendong/faster-whisper-small` |
| 抽音频失败 | 源片路径错 / ffmpeg 不可用（用项目自带 ffmpeg/bin） |
| 转写慢 | 正常（CPU int8）；日志落文件，可后台跑 |
