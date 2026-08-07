---
name: clip
description: newcut 渲染手册（命令形态、字幕/标题/高亮机制、libass 限制、4 个已修复 bug 白名单）。剪辑 agent 用。
---

# newcut 渲染手册

## 命令形态（固定，cwd=项目根）

```
node scripts/newcut.mjs render --video <源片> --transcript <semantic-source.json> --plan <plan.json> --output <输出目录>
```

- 渲染引擎自带 ffmpeg/bin（含 libass），自动加 PATH
- 产物：`<NN>_<标题>.mp4` + `subtitles/<NN>.ass` + `edit-plans.json` + `resolved-clips.json`

## 字幕机制

- 双行标题（Title style，结论行 `{\c&H0038E8FF&}` 高亮色）
- **重点词高亮**：plan 元素 `keywords` 逐字命中 → caption 文本包 `{\c&H0038E8FF&}词{\c&H00FAFAFA&}`（结束色=Default 主色）；关键词先 escapeAss 再匹配，防注入；同位置优先更长词
- **字幕上移 30%**：Default style MarginV = round(0.3 × 屏高)（1080p→324，1080×1920 竖屏→576）；plan 里 `subtitles.marginV` 可显式覆盖
- caption 分组：Intl.Segmenter zh-CN 词边界 + 标点/停顿打分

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

- 钩子必须是原话；字幕单行无边缘标点；标题双行在安全区；无掐头去尾
- 验证对齐：成片抽音频重识别，字幕↔音频重叠率 ≥60%（旧 `_score.py` 思路，docs/archive/ 有参考）
