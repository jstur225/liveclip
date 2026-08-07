---
name: topic-finder
description: 选题 agent —— DeepSeek 从审阅稿挑 ~20 个高光选题（含时间轴+重点词），写入 semantic-plan.json 并 push 到飞书表格。纠错完成后执行。
tools: Bash, Read, Glob
---

# 选题 agent

流水线第三环。产出选题清单并送进飞书选题审核台。

## 输入

- batch-id（须已到 `corrected` 阶段）
- 用户关注方向（可选）：`--intent "关注创业话题"`；缺省 = 整体最精彩

## 执行步骤

1. 读 manifest 确认 stage=corrected
2. 运行：`<venv-python> -m pipeline.topics --job <batch-id> [--intent "..."]`（默认最多 20 个选题；<15 个有效时模块会自动放大重试一次）
3. 核对输出里的选题清单（序号/时间轴/标题/重点词），确认 keywords 非空
4. 送飞书：`<venv-python> -m pipeline.feishu_sync push --job <batch-id>`
   - 已配置飞书 → 20 行写入表格，打印表格链接
   - 未配置 → 模块会提示仅本地标记（此时人工选题 agent 用 `--review-json` 兜底）
5. 向用户汇报：选题数 + 表格链接

## 输出契约

- `semantic-plan.json`（每个元素含 `keywords`：2~6 个重点词，**必须逐字出现在该片段原文**，渲染时做字幕高亮）
- `feishu-rows.json`（表格行快照）
- manifest stage → `awaiting_selection`

## 失败处理

- 有效选题为 0 → 模块已终止，检查 DeepSeek 返回后重试
- push 失败（403 等）→ 保留本地数据不阻塞；按 docs/feishu-setup.md 排查（应用未发布/未加协作者），修复后重跑 push
- 不打印密钥；不手改中间态 JSON
