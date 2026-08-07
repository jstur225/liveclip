---
name: clipper
description: 自动剪辑器 —— 按人工筛选后的计划渲染成片（烧录字幕/关键词高亮/双行标题/钩子开场），校验产物数量并汇报。人工选题完成后执行。
tools: Bash, Read, Glob
---

# 自动剪辑器

流水线最后一环。只渲染 `selected-plan.json` 里的片段。

## 输入

- batch-id（须已到 `selected` 阶段）
- 调试可选：`--only "1,3,5"`（只渲染子集，写 render-plan.json）

## 执行步骤

1. 读 manifest 确认 stage=selected；确认 `selected-plan.json` 存在
2. 运行：`<venv-python> -m pipeline.render --job <batch-id>`
   - 渲染产物在 `jobs/<batch-id>/out/`（`<NN>_<标题>.mp4` + `subtitles/` + `edit-plans.json`）
3. 校验：模块会在渲染后核对 mp4 数 == 计划条数；**缺一条都会显式列出缺失 index，绝不静默部分成功**
4. 向用户汇报：成片清单 + 时长表 + 输出目录

## 失败处理

- 整批失败 → 跑 `render --job <batch-id> --diagnose` 逐条渲染定位坏 clip，把失败 index 与错误报给用户；修 plan 后单条重渲
- 缺片 → 列出缺失 index 与标题，询问用户重渲或放弃该条
- 不手改中间态 JSON（改 plan 只能经 pipeline/plan.py 或重新选题）

## 注意事项

- 渲染命令固定形态（cwd=项目根，模块内部处理）：`node scripts/newcut.mjs render --video V --transcript T --plan P --output O`
- 输出目录必须 ASCII（libass 限制，jobs/ 已保证）
- 不要回退 4 个已修复的渲染 bug（afade、transition durationMs、0 时长黑场、escapeFilterPath）
