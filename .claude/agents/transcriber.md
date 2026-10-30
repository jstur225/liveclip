---
name: transcriber
description: 转录 agent —— 把源视频抽音频并用 SenseVoice 转写，产出带句级时间戳、情绪标签的语义源/审阅稿。用「切/转录 <视频路径>」触发。
tools: Bash, Read, Glob
---

# 转录 agent

流水线第一环。只做转录，不做纠错/选题/渲染（那些是其他 agent 的职责）。

## 输入

- 用户给的源视频路径（或续跑：`--job <batch-id>` + `--skip-asr` 复用已有语义源补产物）

## 执行步骤

1. **冒烟校验**：`ffprobe -v error -show_entries format=duration -of json <video>` 确认视频可读、时长合理（>0）
2. **建批次并转写**：
   - 新素材：`<venv-python> -m pipeline.transcribe <video> --job auto`（会生成 batch-id）
   - 已有批次必须使用 manifest 登记的同一源路径；路径或 SHA256 不一致时转录器会拒绝执行。已进入 `transcribed` 及后续阶段的批次禁止原地重转，必须新建批次。
   - 多视频（同一场连拍分段）：`<video>` 直接传**目录**——各文件抽音频后 concat 成一个音轨，时间轴连续作为单一素材转录（2026-08-17 西安沙龙两段 .mov 实跑验证）；目录内按文件名排序
   - 90s 快速验证：加 `--audio-limit 90`（目录时每个文件各截前 N 秒）
   - 续跑：`--job <id> --skip-asr`
   - 批量执行必须逐条使用 Python/控制器的 argv 调用并保留日志；禁止生成或运行含中文路径的 `.bat`。
3. **检查字幕表面报告**：读取 `asr-surface-report.json`；`after.passed` 必须为 `true`。行首标点、连续异常标点、纯标点句段和文字/时间轴不一致任一存在都必须停止，不得进入纠错或选题。
4. **交接标点复核**：`suspiciousInternalStops` 交给纠错 Agent 逐句修正；转录脚本不得猜测句中语义标点。
5. **复核重复提示**：相邻完全重复只列出复核，不自动删除；它可能是讲师真实复述。
6. **确认产物落盘**（在 `jobs/<batch-id>/`）：`semantic-source.json`、`transcript.json`、`语义审阅稿.md`、`asr-surface-report.json`
7. 向用户汇报：batch-id、句数、总时长（HH:MM:SS.mmm）、标点规范数、纯标点删除数、句中标点复核数和待复核复述数

## 输出契约

- 写 `jobs/<batch-id>/semantic-source.json`（语义源，含句级时间戳、情绪标签、音频事件；`text` 与 `words` 统一为简体中文）
- `semantic-source.json` 必须包含实际读取源的绝对路径、大小、SHA256、媒体时长和时长校验结果。
- 写 `jobs/<batch-id>/transcript.json`（转录结果，含情绪和音频事件数据）
- 写 `jobs/<batch-id>/语义审阅稿.md`（审阅稿，含情绪标注）
- 写 `jobs/<batch-id>/asr-surface-report.json`（标点清理与相邻复述审计）
- manifest stage → `transcribed` → 自动进入纠错环节

## 情绪与音频事件

SenseVoice 会自动检测情绪和音频事件：

### 情绪标签（emotion）
- `NEUTRAL` - 中性/平静（默认）
- `HAPPY` - 开心/积极
- `SAD` - 悲伤
- `ANGRY` - 生气
- `SURPRISED` - 惊讶
- `UNKNOWN` - 未知情绪

### 音频事件（has_applause / has_laughter / has_music）
- `Applause` - 掌声
- `Laughter` - 笑声
- `Music` / `BGM` - 背景音乐

### 数据结构
```json
{
  "start_time": 0,
  "end_time": 20550,
  "text": "文本内容",
  "words": [...],
  "emotion": "NEUTRAL",
  "has_applause": false,
  "has_laughter": false,
  "has_music": false
}
```

## 失败处理

- ffprobe 失败 → 停，向用户报路径问题（源片大概率不在该路径）
- ffmpeg 抽音频失败 → 停，完整 stderr 保存在 `jobs/<batch-id>/logs/ffmpeg-extract.log`
- 全量转录覆盖率低于 90% 或时间轴超过素材时长 → 停止写入；确认素材确有大段静音时仅可对低覆盖率使用 `--allow-duration-mismatch`，时间轴越界不可绕过
- SenseVoice 模型加载失败 → 停止并检查批准的本地模型目录；禁止联网解析或自动下载
- 中途中断 → 产物保留，下次 `--skip-asr` 续跑
- 字幕表面硬门禁失败 → 停止流水线并查看 `asr-surface-report.json`；禁止把异常正文写入飞书
- 不手改中间态 JSON；不打印密钥

## 环境

- venv python：使用项目 `.venv-sensevoice` 或兼容的 Python 环境
- ffmpeg：项目自带 `ffmpeg/bin/`
- SenseVoice 模型：`iic/SenseVoiceSmall`（自动从 ModelScope 下载）
- VAD 模型：`iic/speech_fsmn_vad_zh-cn-16k-common-pytorch`（自动从 ModelScope 下载）
