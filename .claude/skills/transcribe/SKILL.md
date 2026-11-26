---
name: transcribe
description: SenseVoice 转录操作手册（模型、参数、情绪标签、音频事件、常见失败）。转录 agent 用。
---

# SenseVoice 转录手册

## 模型与参数

- **默认模型：`iic/SenseVoiceSmall`**（FunASR 框架，自动从 ModelScope 下载）
- **VAD 模型：`iic/speech_fsmn_vad_zh-cn-16k-common-pytorch`**（自动从 ModelScope 下载）
- **唯一转录模型：SenseVoice**（项目不提供其他 ASR 入口或回退模型）
- 设备：CPU（int8 量化）
- 音频：16kHz 单声道 wav（`ffmpeg -vn -ac 1 -ar 16000`）
- 输出：OpenCC `t2s` 统一为简体中文，并同步更新 `text` 与逐字 `words`

## 字幕表面质量硬门禁

转录结束后必须运行字幕表面规范化并写出 `asr-surface-report.json`。这是进入纠错和选题前的硬门槛，不是可选美化：

- 自动删除没有任何有声字词的纯标点句段。
- 自动删除句段开头悬空的 `，。！？；：、` 等句法标点。
- `，，`、`。。`、`？。` 等连续异常标点只保留一个语义最强标记。
- 只允许修改无声标点和空白；非标点字符及真实字词时间戳必须逐字保持。
- 行首标点、连续异常标点、纯标点句段、文字与字词时间轴不一致，任一项不为零即停止流水线。
- `我们还是。比较…`、`公开。课` 这类疑似句中错断写入标点复核清单。纠错阶段修正能确认的断句，其余疑点继续随流程进入选题后的字幕复核。
- 相邻完全重复的有声文字写入复核清单；可能是讲师真实复述，不得自动删除。

## 为什么是 SenseVoice

SenseVoice 是项目唯一转录引擎：
- **本地运行**：模型下载完成后无需外部 ASR API
- **情绪检测**：自动识别说话者情绪（HAPPY/SAD/ANGRY/NEUTRAL/SURPRISED/UNKNOWN）
- **音频事件**：自动检测掌声、笑声、背景音乐
- **句子级时间戳**：通过 `sentence_timestamp=True` 隐藏参数获取
- **语言检测**：自动识别语言（支持中英日韩粤语等）

## 关键参数

```python
model = AutoModel(
    model="iic/SenseVoiceSmall",
    vad_model="iic/speech_fsmn_vad_zh-cn-16k-common-pytorch",
    vad_kwargs={"max_single_segment_time": 30000},
    device="cpu",
    disable_update=True,
)

res = model.generate(
    input=audio_file,
    cache={},
    language="zh",          # 中文转录
    use_itn=True,           # 逆文本正则化（数字、日期等）
    batch_size_s=60,        # 批处理大小
    sentence_timestamp=True, # 隐藏参数：句子级时间戳
)
```

## 情绪标签提取

SenseVoice 输出格式：
```
<|zh|><|NEUTRAL|><|Speech|><|withitn|>文本内容
<|zh|><|HAPPY|><|Speech|><|Applause|><|withitn|>文本内容
```

### 情绪标签（emotion）
- `NEUTRAL` - 中性/平静（默认）
- `HAPPY` - 开心/积极
- `SAD` - 悲伤
- `ANGRY` - 生气
- `SURPRISED` - 惊讶
- `UNKNOWN` - 未知情绪（`EMO_UNKNOWN`）

### 音频事件（has_applause / has_laughter / has_music）
- `Applause` - 掌声
- `Laughter` - 笑声
- `Music` / `BGM` - 背景音乐

### 提取逻辑
- 只提取第一个句子的标签（避免整个段落被标记为单一情绪）
- 音频事件检查整个文本（因为笑声/掌声可能出现在任何位置）

## 句子级时间戳

SenseVoice 的 `sentence_timestamp=True` 参数会在 `sentence_info` 中返回句子级时间戳：
```python
sentence_info = item.get("sentence_info", [])
# [{"text": "句子文本", "start": ms, "end": ms}, ...]
```

**注意**：`sentence_info` 中的文本不包含情绪标签，需要从段落级文本（`item.get("text", "")`）提取标签。

## 词级时间戳

正式流程使用 SenseVoice `output_timestamp=True` 返回的真实字词时间戳。字幕表面规范化只能清理不对应有声字词的标点，禁止为了排版重建或移动真实字词时间戳。

## 常见失败

| 现象 | 处理 |
|---|---|
| 模型加载失败 | 检查批准的本地 ModelScope 缓存或 `SENSEVOICE_*_MODEL_DIR`；系统禁止自动下载 |
| 抽音频失败 | 源片路径错 / ffmpeg 不可用（用项目自带 ffmpeg/bin） |
| 转写慢 | 正常（CPU int8）；日志落文件，可后台跑 |
| 情绪标签全是 NEUTRAL | 正常（SenseVoice 对中性语音检测较保守） |
| 情绪标签全是 HAPPY | 检查 `_extract_tags` 函数是否只提取第一个句子的标签 |
| 出现行首标点、双标点或纯标点行 | 不得继续选题；查看 `asr-surface-report.json`，修复转录表面规范化后重跑 |
