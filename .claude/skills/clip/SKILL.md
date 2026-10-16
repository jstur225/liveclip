---
name: clip
description: newcut 渲染引擎手册。正式录制必须消费字幕终稿与标题布局双重批准的计划；旧 plan/render 路径仅供历史批次参考。
---

# newcut 渲染手册

> 当前边界（2026-08-25）：正式录制必须消费 `render-layout-plan.json` 且 stage=`layout_ready`，同时校验字幕终稿和标题布局指纹。

## 命令形态（固定，cwd=项目根）

```
node scripts/newcut.mjs render --video <源片> --transcript <semantic-source.json> --plan <plan.json> --output <输出目录>
```

- 渲染引擎自带 ffmpeg/bin（含 libass），自动加 PATH
- 产物：`<NN>_<标题>.mp4` + `subtitles/<NN>.ass` + `edit-plans.json` + `resolved-clips.json`

## 字幕机制

- 1~2行标题是独立事件；每行字号和坐标独立，只对布局计划指定的完整词使用高亮色
- **重点词高亮**：plan 元素 `keywords` 逐字命中 → caption 文本包 `{\c&H0038E8FF&}词{\c&H00FAFAFA&}`（结束色=Default 主色）；关键词先 escapeAss 再匹配，防注入；同位置优先更长词
- **字幕高度 25%**：Default style MarginV = round(0.25 × 屏高)（1080p→270px）；plan 里 `subtitles.marginV` 可显式覆盖
- **字幕无背景块**：BorderStyle=1（Outline + Shadow），无黑色背景
- **标题实测自适应**（2026-08-25）：上下行分别用同一套libass试绘并读取真实像素边界，每行最终可见宽度必须为画布80%±1%；字号允许不同，任一行失败即停止
- **字幕字号 85px**（2026-08-24）：以1080短边为基准；竖屏1080×1920保持85px，素材分辨率不参与二次缩放
- **字幕固定字号单行**（2026-08-24）：每个时间轴事件最多13字且只显示一行；超量优先按标点、中文词边界和停顿拆到下一事件，不允许 `\\N` 换行、缩字号或横向溢出
- **飞书标题显示规则**：`title-layout` 按语义输出1~2行，拼接必须逐字等于飞书标题；禁止渲染时按字数自动乱拆
- **飞书终稿强制**：标题与字幕只允许来自字幕回读 Agent 生成的批准计划；不允许“没读到就用本地原版”的兜底
- **删除语义**：飞书行内缺失的连续文字按逐字时间移除媒体；缺失整行则移除整句媒体；字词替换只改变字幕
- caption 分组：Intl.Segmenter zh-CN 词边界 + 标点/停顿打分

## 无语音删除与高光

- 正式录制前必须运行 `python -m pipeline.speech_activity --job <batch-id>`，只消费与当前素材指纹一致的 `speech-activity.json`。
- FSMN-VAD确认连续无人讲话严格超过1000ms时，音频和画面整段删除，不保留气口；禁止用字幕空白或字词时间戳间隔代替人声检测。
- 批准字幕的 ASR 时间框不是连续人声证明。冲突时只保护 VAD 已确认的人声小岛及前后150ms，字幕时间框内部剩余的连续长静音仍删除；残留岛桥接不得跨过这些人声小岛。
- 渲染前核对 `noSpeechReconciliation` 时长守恒；出现无法解释的毫秒差额立即失败，禁止恢复“批准 sourceSpans 整段优先”的旧策略。
- 自动层不删除任何检测到的人声，不清理“嗯、啊、就是、就就”或语义重复；人工未在飞书删除就必须保留。
- 高光只能是连续1~3句且最终时长不超过5秒；以停顿整理后的正文时间计算，起点小于5秒时取消前置。
- 没有合格高光时直接从正文开头播放，不硬凑、不复制开头句。

## 4 个已修复的渲染 bug（白名单，禁止回退）

1. 音频淡出用 `afade`（不是 `fade`）——fade 对音轨无效
2. transition 时长取 `clip.transition?.durationMs`
3. 0 时长黑场段必须跳过（否则 validateEditTimeline 抛错）
4. `escapeFilterPath`：滤镜里路径反斜杠→正斜杠、冒号转义 `\:`

## libass 限制（Windows）

- libass 的 fopen 走窄字符 API，**打不开含非 ASCII 的路径**（中文目录/文件名）
- 已修复：.ass 路径含非 ASCII 时自动落系统临时目录（`%TEMP%\newcut-ass\`）再烧录
- 视频文件名可中文（ffmpeg 自带 I/O 无此限制），输出目录仍建议 ASCII

## 质量检查

- 首轮录制1~3条样片，合计覆盖改字、行内删除、整行删除；一条覆盖全部时只录一条
- 钩子必须是原话、来自正文第5秒以后且最终不超过5秒；字幕单行、固定85px且不得溢出；标题实测占宽80%±1%；人工删除区间不得残留声音或画面；`layoutAudit.status`必须为passed
- 验证对齐：成片抽音频重识别，字幕↔音频重叠率 ≥60%（旧 `_score.py` 思路，docs/archive/ 有参考）
