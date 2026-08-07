# liveclip

把直播、访谈、长视频自动切成可发布的观点短视频。流水线五个环节各自独立：

```
素材 → 转录 → AI 纠错 → AI 选题(20) → 飞书人工勾选(15) → 渲染成片(15)
```

每个环节是一个 Claude Code agent + skill（见 `.claude/agents/`、`.claude/skills/`），环节间
由 `jobs/<batch-id>/manifest.json` 状态机驱动，不建一体化 CLI。

## 特点

- **本地转录**：faster-whisper small（CPU int8，~3.8x 实时），词级时间戳按字符拆分，无需漂移校正
- **DeepSeek 纠错**：同音字修正，1:1 非标点字数不变式保证时间戳不漂移
- **AI 选题**：语义选题 20 条（标题/核心观点/时间轴/重点词），U 区间引用，不按关键词硬切
- **飞书审核台**：选题写进多维表格，人工把想要的改「选中」，读回后只渲染选中的
- **字幕重点词高亮** + 字幕上移 30%（屏高比例制），烧录在成片里，不依赖剪映
- **可审计**：每批次 manifest + 日志 + 编辑计划（edit-plans.json）全量落盘

## 快速开始

```bash
# 0. 前置：复制 .env.example 为 .env，填 DEEPSEEK_API_KEY
cp .env.example .env

# 1. 建 batch 并转录（83 分钟素材约 22 分钟，可后台）
python -m pipeline.transcribe <视频路径> --job auto

# 2. 纠错 / 选题（DeepSeek）
python -m pipeline.correct --job <batch-id>
python -m pipeline.topics --job <batch-id>

# 3. 人工勾选：写飞书（或 --review-json 兜底），在表格里改「选中」
python -m pipeline.feishu_sync push --job <batch-id>
python -m pipeline.feishu_sync pull --job <batch-id> --wait 60

# 4. 渲染选中切片
python -m pipeline.render --job <batch-id>
```

更自然的用法：在 Claude Code 里直接说「切 `<视频>`」或「继续 batch `<id>`」，
流水线 agent 会按阶段接管。完整流程：

1. `切 D:/ai/自动剪辑/xxx.mp4` — 建 batch 转录
2. `继续 batch <id>` — 依次纠错、选题、写飞书
3. 打开表格链接，把想要的 15 条状态改为「选中」，回复「选好了」
4. `继续 batch <id>` — 读回勾选结果并渲染

## 飞书接线

选题审核台需要企业自建应用（应用 ID/Secret → `.env`）并发布、加为表格协作者。
全程约 10 分钟，逐步操作见 **`docs/feishu-setup.md`**。
未配置飞书时流水线可用 `--review-json` 本地文件兜底，不影响其余环节。

## 项目结构

```
pipeline/                 # Python 执行层
  core/                   #   job 状态机 / utils / DeepSeek 封装
  transcribe.py correct.py topics.py feishu_sync.py plan.py render.py
scripts/                  # newcut 渲染引擎（node + ffmpeg + libass）
models/faster-whisper-small/
jobs/<batch-id>/          # 每批次：manifest.json + logs/ + 中间产物 + out/
docs/feishu-setup.md      # 飞书接线手册
.claude/agents/           # transcriber / corrector / topic-finder / human-selector / clipper
.claude/skills/           # transcribe / correct / topic / feishu-bitable / clip
```

## 运行环境

- Python venv：`C:/Users/Win11/.workbuddy/binaries/python/envs/default/Scripts/python.exe`
- Node：`C:/Users/Win11/.workbuddy/binaries/node/versions/22.22.2/node.exe`
- 引擎自带 ffmpeg（`ffmpeg/bin/`），`node scripts/newcut.mjs doctor` 自检

## License

MIT（见 LICENSE）
