# liveclip

把直播/访谈/长视频切成可发布的观点短视频：本地转录 → AI 纠错（可选）→ 词义替换 → AI 选题 → 飞书双台审稿 → 渲染成片。各环节独立 agent + skill，中间产物落 `jobs/<batch-id>/`，由 manifest 状态机驱动；manifest 状态可镜像到飞书「批次进度」表远程查看。

## 触发方式

- **「切 <视频>」**：自动起 transcriber agent，新建 batch 走完整流水线
- **「继续 batch <id>」**：按 manifest.stage 从下一步继续（各 agent 均从 stage 校验开始）
- **「渲染 batch <id> --only 1,3」**：跳过选题，直接渲染指定 index 的切片（要求 stage 已过 selected）

## 环节拓扑

```
素材 → [transcriber] 转录 → [corrector] 纠错（可选，默认跳过）→ [sanitizer] 词义替换 → [topic-finder] 选题 → 飞书双台
      → [human-selector] 人工勾选 → [clipper] 渲染 → out/
```

| agent | 环节 | 产出 | stage |
|---|---|---|---|
| transcriber | 抽音频 + faster-whisper（默认 large-v3-turbo） | semantic-source.json / transcript.json / 语义审阅稿.md | transcribed |
| corrector | DeepSeek 三轮纠错（普通 + 上下文 few-shot + 整段通读，1:1 字数不变式）——**用户 2026-08-07 拍板：升级 large-v3-turbo 后默认跳过纠错**，转写完直接 `update_manifest(stage="corrected")` 过门；纠错仅作按需回退手段（审阅稿错字太多时再跑 correct.py） | 纠错后 source + 审阅稿 | corrected |
| sanitizer | 词义替换（`python -m pipeline.sanitize --job <id>`）：通道 A 词表直替 + 通道 B DeepSeek 按 direction 识别词表外风险词；只改句内文本不动时间轴；替换点写 sanitize-report.json，审阅稿**加粗标注**（用户可见可审） | sanitize-report.json + 覆写 source | sanitized |
| topic-finder | DeepSeek 选题（含 keywords）+ 写表格 + doc 阅读台 | semantic-plan.json + 选题审阅稿.md + feishu-rows.json + 文档 | awaiting_selection |
| human-selector | 用户在飞书双台审稿（文档通读 + 表格勾选）→ pull 读回 → 过滤 | selected-plan.json | selected |
| clipper | newcut 引擎渲染 | out/<NN>_*.mp4 + subtitles/ + render-report.json | rendered |

## 文件契约

- **唯一状态源**：`jobs/<batch-id>/manifest.json`（batchId/sourcePath/stage/status/artifacts/error）。所有环节先 `require_stage` 再干活，干完 `advance_stage`；状态机拒绝回退。stage 链：`created → transcribed → corrected → sanitized → planned → awaiting_selection → selected → rendered`（sanitize 与 correct 都在选题前，纠错跳过时 sanitize 直接吃转录产物）。
- **batch-id**：`b<YYYYMMDD_HHMMSS>_<4hex>`；退出码 0=ok / 1=fail / 2=可重试超时（飞书 pull）/ 3=不完整（0 选中）。
- **状态镜像**：`feishu_sync mirror --job <id> [--progress "45%"]` 把 manifest 状态 upsert 到飞书「批次进度」表（远程看进度）；transcribe 转写中每 50 段自动上报百分比，未配置凭据时静默跳过。
- **产物不可变**：上游文件下游只读；改 plan 只能经 `python -m pipeline.plan` 重新生成，不手改 JSON。
- **U 编号是唯一边界标识**：plan 只引用 `startUtteranceIndex/endUtteranceIndex`（0 基 U 区间），审阅稿/时间轴都从它推导。
- 每环节命令形态（cwd=项目根）：`python -m pipeline.{transcribe,correct,sanitize,topics,plan,render}` + `feishu_sync {init,push,pull,status,mirror,doc}`。详见各 skill。
- **高风险词表**：`config/highrisk_words.json`（用户维护：direction=AI 方向规则，pairs=确定性直替词表）——词表不用穷举，AI 通道按 direction + 词表样例识别词表外风险词。

## 硬性规则

1. **全 ASCII 路径**：新增文件/目录名只用 ASCII；libass 在 Windows 打不开非 ASCII 的 .ass 路径（引擎已把非 ASCII .ass redirect 到 %TEMP%，不要回退）。
2. **凭据只进 `.env`**（gitignored）：App Secret / API Key 不打印、不写进对话/文档/日志；`.env.example` 只放键名。
3. **UTF-8 输出**：python 一律 venv 解释器，入口 `ensure_utf8_stdout()`；写文件用 atomic_write。
4. **python 用 venv**：`C:/Users/Win11/.workbuddy/binaries/python/envs/default/Scripts/python.exe`（有 faster-whisper/openai；系统 PATH python 3.13 是 GBK console，不要用）。node 用 `C:/Users/Win11/.workbuddy/binaries/node/versions/22.22.2/node.exe`（config.NODE_EXE）。
5. **模型**：`models/faster-whisper-large-v3-turbo`（CPU int8，用户 2026-08-07 拍板升级，small 的识别垃圾纠错救不回来）；回退 `.env` 写 `WHISPER_MODEL=faster-whisper-small`。DeepSeek 三轮纠错（普通 + 上下文 few-shot + 整段通读）兜底同音错字，纯 ASR 垃圾（无实义字组合）纠错无解。
6. **render 命令形态固定**：`node scripts/newcut.mjs render --video V --transcript T --plan P --output O`，cwd=项目根，不要改参数名。
7. **不回退渲染 bug 修复**（在 subtitles.mjs / render-semantic-plan.mjs）：音频淡出用 `afade`（不是 fade）；transition 时长取 `clip.transition?.durationMs`；跳过 0 时长黑场段；滤镜路径 escapeFilterPath；**VFR 源绝不在单段上加 fps 滤镜**（会放大 concat 输出时长，149s 计划出 730s 片——fps 只能在 concat 之后统一加）；libass 非 ASCII 临时目录方案；MarginV = 屏高 30% 比例制；keywords 高亮（`{\c&H0038E8FF&}词{\c&H00FAFAFA&}`，结束色=Default 主色）——全部是行为，不是可重构的实现细节。
8. **输出校验**：clipper 渲染后 mp4 数必须等于计划条数，缺哪个 index 显式列出并失败，绝不静默部分成功。

## 飞书表格

- 全局一张「选题表」按批次列过滤；**定稿格式（2026-08-07 固定）**：批次/序号/标题/来源/核心观点/内容/U编号区间/重点词/状态（待选|选中|弃选）。来源=集数+时间轴+时长/字数；内容=逐句带时间戳全文；重点词=语义 keywords 顿号连接。
- 接线：用户照 `docs/feishu-setup.md` 建应用（app_id/secret → .env）→ 表格加应用为协作者（403 最常见原因）→ `python -m pipeline.feishu_sync init --base-token <token>`（init 幂等补字段，改 FIELDS 后重跑即对齐）。
- **审稿唯一主线 = 飞书表格勾选**（用户 2026-08-07 拍板，弃用聊天回复编号）：push 后给表格链接 → 用户在表格把所有行状态改为 选中/弃选（不留待选）→ 回复「选好了」→ `pull --wait`（完成条件：选中≥1 且待选==0；超时 exit 2 问用户继续等还是按当前集走）→ 汇总先给用户复核 → `plan.py`（默认读 feishu-rows.json 的 status，无需 --review-json）。
- **审稿双台（必备，2026-08-07 用户确认）**：飞书**文档**（阅读台）+ 飞书**表格**（勾选台）缺一不可。文档 = `feishu_sync doc --job <id> --create`（无 token 时应用自建；或 `--doc-token <t>` 写已有空白文档），内容 = 完整稿子逐句 `[HH:MM:SS] 文本` 全文，**重点词黄色高亮**（`text_element_style.background_color=3` 整数枚举码，样式必须嵌 text_run 内否则静默失效；词源=该片段语义 keywords（preflight 已保证逐字出现）+ 片段高频实词；标题/来源行不高亮）+ **词义替换点加粗下划线标注**（读 sanitize-report.json）；文档 token 记录在 manifest artifacts.reviewDocUrl。表格 = push 后用户改状态勾选。
- **批次进度镜像表**：「批次进度」子表（批次/环节/状态/进度/更新时间/说明），`init` 幂等建表，`mirror` upsert；远程看批次进度用。建表后 `.env` 写入 FEISHU_BATCH_TABLE_ID。
- 未配置凭据时：push 本地标记、pull 用 `--review-json <file>`（`[{"index":1,"selected":true}]`）兜底，等效人工勾选。

## 目录

```
pipeline/                 # Python 执行层（config.py + core/ + 5 环节模块）
scripts/                  # newcut 渲染引擎（迁移自旧项目，含 ffmpeg）
models/faster-whisper-large-v3-turbo/   # 默认；small 保留可回退
workspace/raw/source-manifest.json   # 源视频登记（重素材原地引用，不复制）
jobs/<batch-id>/          # 批次产物 + logs/
docs/feishu-setup.md      # 飞书接线用户手册
.claude/agents/ .claude/skills/      # 5 agent + 5 skill
```

## 常见任务

- **转录慢**：正常（CPU int8 ~3.8x 实时），日志在 `jobs/<id>/logs/`，可后台跑
- **选题不足 15 条**：topic-finder 自动放大重试一次；仍不够就按实际条数给用户
- **pull 超时（exit 2）**：表格里还有「待选」，问用户继续等还是按当前已勾选处理
- **0 选中（exit 3）**：用户没勾任何行，重新引导勾选
- **模型损坏**：从 ModelScope 重下 `pengzhendong/faster-whisper-large-v3-turbo`（需 model.bin/config.json/tokenizer.json/vocabulary.txt）
