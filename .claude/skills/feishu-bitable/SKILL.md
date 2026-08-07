---
name: feishu-bitable
description: 飞书多维表格选题审核台手册（表格 9 列定稿格式、init/push/pull/status/doc 用法、docx 重点词高亮规格、错误码排查、无凭据兜底）。人工选题 agent 用。
---

# 飞书多维表格手册

## 表格结构（全局一张「选题表」，多批共用，按批次列过滤）

**定稿格式（用户 2026-08-07 拍板固定，改列需同步改 `feishu_sync.py` 的 FIELDS 常量 + `topics.py` 的 build_feishu_rows + 本表）**：

| 列 | 类型 | 说明 |
|---|---|---|
| 批次 | 文本 | batch-id，读回过滤依据 |
| 序号 | 数字 | plan item 的 index，join 键 |
| 标题 | 文本 | 主列，`D{n}｜主标题：结论` |
| 来源 | 文本 | `集数 [HH:MM:SS–HH:MM:SS]｜N 分钟 / ~N 字` |
| 核心观点 | 文本 | item.coreViewpoint 一句话 |
| 内容 | 文本 | 逐句带时间戳的字幕全文 |
| U编号区间 | 文本 | `U0012 - U0023` |
| 重点词 | 文本 | 语义 keywords 顿号连接（semantic-plan 可能为空） |
| 状态 | 单选 | 待选 / 选中 / 弃选（写入即「待选」） |

## 子命令

```
python -m pipeline.feishu_sync init [--base-token <token>]  # 幂等建表补字段（改 FIELDS 后重跑即对齐），回写 .env
python -m pipeline.feishu_sync push --job <batch-id> [--replace]  # 写行（--replace 先删旧行），stage → awaiting_selection
python -m pipeline.feishu_sync pull --job <batch-id> [--wait 30] [--poll-interval 30]
python -m pipeline.feishu_sync status --job <batch-id>     # 只读汇总 + 表格链接
python -m pipeline.feishu_sync doc --job <batch-id> [--create | --doc-token <t>] [--wipe]  # 审阅阅读台：完整稿子写入飞书文档（逐句时间轴 + 重点词高亮）
```

退出码：0 成功 / 1 失败 / 2 超时仍有待选（可重试）/ 3 0 选中。

## 人工等待协议（唯一主线，2026-08-07 拍板）

**审稿双台缺一不可**：飞书文档（阅读台：完整稿子 + 逐句时间轴 + 重点词高亮）+ 飞书表格（勾选台）。
流程：doc 建阅读台 → 给两个链接 → 用户通读文档、在表格把所有行状态改为 选中/弃选（不留待选）→ 回复「选好了」→ `pull --wait` 读回。
pull 完成条件：**选中≥1 且待选==0**。汇总先展示给用户复核数量，再跑 plan.py（默认读 feishu-rows.json 的 status）。
不再把审阅稿贴聊天里回复编号（仅未配置凭据时兜底）。

## docx 审阅阅读台（doc 子命令，必备，规格固定）

- 创建：`--create` 应用自建文档（`POST /docx/v1/documents`，实测可写）；或 `--doc-token` 指向空白文档（分享设「组织内可编辑」即可读写，无需加协作者）；文档链接存 manifest artifacts.reviewDocUrl
- 写入目标非空时拒绝覆盖，`--wipe` 显式确认
- 布局与本地 选题审阅稿.md 一致：H1 标题 + H2 每条 + 逐句行
- 高亮词源：该片段语义 keywords（preflight 已保证逐字出现在片段原文）+ 从片段高频实词补选（`_clip_word_freq`）
- 高亮样式：黄色 `text_element_style = {"background_color": 3}`（3=黄色整数枚举码，非 RGB）——**样式必须嵌在 text_run 里**，元素级字段会被 API 静默忽略
- 逐字命中：`_highlight_segments` 贪心最长优先、不重叠切分；标题/来源行不高亮
- 实现位置：`pipeline/topics.py` 的 `build_review_blocks` / `_highlight_segments` / `_line_highlights`

## 错误排查

| 错误码 | 含义 | 处理 |
|---|---|---|
| 403 / 99991672 | 应用未发布 或 未加为表格协作者 | 查 docs/feishu-setup.md 第 4、5 步 |
| 11404 | base token 错 | 重新复制 URL token |
| 1254001 | 操作过于频繁 | 稍后重试 |
| 1260 | 无权操作 | 检查应用权限已开通并发布 |

## 无凭据兜底

未配置飞书时：push 仅本地标记；pull 用 `--review-json <file>`，
文件格式 `[{"index":1,"selected":true}]`，等效于人工在表格勾选（聊天回复「选 1,3,5…」转换而来）。

## 凭据安全

App ID/Secret 只存 `.env`（gitignored）；任何环节不打印密钥值。
