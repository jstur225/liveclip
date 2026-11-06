---
name: highlight
description: 独立高光 Agent 操作手册：读取飞书当前正文，全批次逐条决定独立高光或正文前5秒，只更新高光片段并回读核验。
---

# 独立高光 Agent

## 强制位置

```text
title_agent → feishu_sync push → highlight_agent → 用户飞书审阅
→ feishu_sync pull → subtitle_reader → title_layout → render
```

标题完成时，飞书行里的 `高光片段` 只能是临时值 `待高光Agent审核`。在把表格交给用户审阅前，必须运行本流程把所有临时值替换成真实决定。

## 命令

```powershell
python -m pipeline.highlight_agent prepare --job <batch-id>
# Agent 完整阅读 highlight-task.md，并填写全部 highlight-proposals.json
python -m pipeline.highlight_agent apply --job <batch-id> --dry-run
python -m pipeline.highlight_agent apply --job <batch-id>
```

## 每条决定

- `highlight`：从飞书当前“内容”逐字复制连续1~3行；正文起点5秒后；原时间轴总跨度≤5秒。
- `body_opening`：通读整条后确认没有更强、更完整的后文短句；写入 `运用视频本身前5秒`。
- 两种模式都必须填写具体理由。不得因旧 `hook`、空值、默认值或未完成阅读而批量选择正文开头。

## 写入边界

- prepare/apply 都重新读取飞书；标题或内容在两步之间变化时，整批拒绝并重新 prepare。
- 必须恰好覆盖该批次全部记录，按 `recordId` 写入。
- 正式 apply 的字段增量只能包含 `高光片段`；不改标题、内容、状态、账号或 stage。
- 写后必须再次读取飞书，本批实际选题逐条一致才算完成。
- apply 生成 `highlight-selection-audit.json`，manifest 登记 `highlightSelectionAudit`。

## 后续人工权力

独立 Agent 给出的是飞书初始高光建议。用户之后可以直接修改 `高光片段`；`subtitle_reader` 和每次 `render` 都重新读取飞书，因此用户终稿始终覆盖 Agent 结果。

## 重跑

用户修改飞书标题或正文后需要重新评估时，再次运行 `prepare`，重新填写全批次提案并 apply。已到 `subtitle_approved` 或 `layout_ready` 也允许重跑；stage 不回退，录制前仍会回读最新高光。

任何 `feishu_sync push`（包括 `--replace` 重推）都会把旧 `highlightSelectionAudit` 置为无效，并把新行高光恢复为 `待高光Agent审核`；因此重推后必须完整重跑本 Agent，不能沿用旧审计。
