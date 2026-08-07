---
name: feishu-bitable
description: 飞书多维表格选题审核台手册（表格结构、init/push/pull/status 用法、错误码排查、无凭据兜底）。人工选题 agent 用。
---

# 飞书多维表格手册

## 表格结构（全局一张「选题表」，多批共用，按批次列过滤）

| 列 | 类型 | 说明 |
|---|---|---|
| 批次 | 文本 | batch-id，读回过滤依据 |
| 序号 | 数字 | plan item 的 index，join 键 |
| 标题 | 文本 | 主列 |
| 核心观点 | 文本 | 一句话 |
| 时间轴 | 文本 | `HH:MM:SS.mmm - HH:MM:SS.mmm` |
| U编号区间 | 文本 | `U0012 - U0023` |
| 重点词 | 文本 | 顿号分隔 |
| 状态 | 单选 | 待选 / 选中 / 弃选（写入即「待选」） |

## 子命令

```
python -m pipeline.feishu_sync init --base-token <token>   # 幂等建表建字段，回写 .env
python -m pipeline.feishu_sync push --job <batch-id>       # 写 20 行，stage → awaiting_selection
python -m pipeline.feishu_sync pull --job <batch-id> [--wait 30] [--poll-interval 30]
python -m pipeline.feishu_sync status --job <batch-id>     # 只读汇总
```

退出码：0 成功 / 1 失败 / 2 超时仍有待选（可重试）/ 3 0 选中。

## 人工等待协议

给用户表格链接 → 用户把想要的选题状态改「选中」→ 回复「选好了」→ pull 读回。
pull 汇总先展示给用户复核数量，再生成 selected-plan.json。

## 错误排查

| 错误码 | 含义 | 处理 |
|---|---|---|
| 403 / 99991672 | 应用未发布 或 未加为表格协作者 | 查 docs/feishu-setup.md 第 4、5 步 |
| 11404 | base token 错 | 重新复制 URL token |

## 无凭据兜底

未配置飞书时：push 仅本地标记；pull 用 `--review-json <file>`，
文件格式 `[{"index":1,"selected":true}]`，等效于人工在表格勾选。

## 凭据安全

App ID/Secret 只存 `.env`（gitignored）；任何环节不打印密钥值。
