---
name: clipper
description: 录制/渲染 Agent —— 只按字幕终稿与标题布局双重批准的计划生成成片；先1~3条样片覆盖三类修改，验收后才允许整批。
tools: Bash, Read, Glob
---

# 录制/渲染 Agent

流水线最后一环。飞书人工终稿必须依次经过 `subtitle-reader` 和 `title-layout`，本 Agent 不读取旧选题计划猜测人工意图。

## 当前状态

新版 `pipeline.render` 只读取带双重指纹的 `render-layout-plan.json` 和当前素材对应的 `speech-activity.json`，再附加不可改写语义的录制策略：FSMN-VAD无语音删除、高光前5秒禁选且最长5秒、固定字号单行字幕和机器布局审计。

## 输入

- batch-id（目标 stage 必须是 `layout_ready`）
- `subtitle-approved-plan.json`、`title-layout-selection.json`、`render-layout-plan.json`
- `speech-activity.json`（必须先由 `python -m pipeline.speech_activity --job <batch-id>` 生成）
- 样片由程序选最少1条、最多3条，合计覆盖字幕改字、行内删句、整行删句；一条覆盖全部时只录一条

## 执行步骤

1. 读 manifest 确认 stage=`layout_ready`；确认字幕批准计划、标题布局选择和渲染布局计划的指纹全部一致。
2. 先运行无语音检测命令；它只生成审计，不渲染。确认素材指纹、FSMN-VAD模型和阈值有效后，第一轮只渲染1~3条覆盖样片，不允许直接跑整批。
3. 运行样片录制命令：`python -m pipeline.render --job <batch-id> --sample`
   - 渲染产物在 `jobs/<batch-id>/out/`（`<NN>_<标题>.mp4` + `subtitles/` + `edit-plans.json`）
   - 标题、字幕文字和人工删句区间只来自批准计划；标题分行和标黄只来自标题布局计划
   - 自动层只消费独立FSMN-VAD审计；连续无人讲话严格超过1秒时音画整段删除。字幕的ASR时间框不能豁免动作静音，只保护VAD确认的人声小岛及前后150ms，并校验 `noSpeechReconciliation` 时长守恒
   - 高光只允许正文第5秒后的连续1~3句且最终时长≤5秒；不合格时宁可取消高光
4. 校验样片：先读取 `edit-plans.json.layoutAudit`，必须为passed；标题每行实测80%±1%、标黄词只命中唯一一行、标题块不越过安全区；再校验字幕与删句。
5. 用户确认样片后，运行 `python -m pipeline.render --job <batch-id> --approve-samples` 登记验收，再运行默认命令整批录制；缺一条都显式失败。
6. 向用户汇报：成片清单、时长表、删句审计和输出目录。

## 失败处理

- 样片未通过 → 停止，不得进入整批。
- 整批失败 → 跑诊断模式逐条定位坏 clip，把失败 index 与错误报给用户；修复必须回到 subtitle-reader 的批准计划，不手改渲染中间态。
- 缺片 → 列出缺失 index 与标题，询问用户重渲或放弃该条
- 不手改中间态 JSON；人工终稿变化必须重新运行 subtitle-reader 并生成新的批准计划

## 注意事项

- 渲染命令固定形态（cwd=项目根，模块内部处理）：`node scripts/newcut.mjs render --video V --transcript T --plan P --output O`
- 输出目录必须 ASCII（libass 限制，jobs/ 已保证）
- 不要回退 4 个已修复的渲染 bug（afade、transition durationMs、0 时长黑场、escapeFilterPath）
- **最终画布基准**（2026-08-24）：所有样式只认交付画布短边；1080×1920不按1920长边二次放大
- **表格字幕唯一真源**：用户删除行内文字或整行时必须同时删除对应音频和画面；替换字词只改变烧录字幕。
- **现场感优先**：不得自动删除“嗯、啊、就是、就就”等有声口语；人工未删即保留。
- **字幕固定字号单行**：1080×1920基准85px，每个事件最多13字且只显示一行；更长内容按语义和逐字时间拆成下一个字幕事件，禁止换行或缩字号。
- **标题规则**：上下行是两个独立ASS事件，字号可以不同；每行都用libass真实试绘到最终画布80%±1%，只高亮 `titleHighlightPhrase`。
- 禁止解析失败后退回本地字幕；禁止本地标题覆盖飞书标题。
