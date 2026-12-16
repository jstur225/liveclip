---
name: feishu-bitable
description: 飞书多维表格选题与字幕终稿审核台手册。push 已可用；终稿回读必须经 subtitle-reader，禁止旧 pull→plan→render 快捷路径。
---

# 飞书多维表格手册

业务规则以 `docs/LIVECLIP_WORKFLOW.md` 为准，当前批次按 `ipProfile` 路由到各IP选题子表，新增字段以 `pipeline.feishu_sync.FIELDS` 为准。以下旧字段表、来源格式代码及手工双台/样片流程仅供历史批次查阅，不覆盖当前控制器：新素材默认V2，先上传审核草稿再等人工“选题好了”和“字幕精修好了”；独立选题批次不运行推送后的旧高光任务。

## 历史表格结构（当前各IP子表字段以程序为准）

**定稿格式（2026-08-07 定 9 列，2026-08-17 加「适用账号」→ 10 列，2026-08-17 用户删除「重点词」→ 9 列；改列需同步改 `feishu_sync.py` 的 FIELDS 常量 + `topics.py` 的 build_feishu_rows + 本表）**：

| 列 | 类型 | 格式 | 示例 |
|---|---|---|---|
| 批次 | 文本 | batch_id | `b20260820_181921_b79f` |
| 序号 | 数字 | 数字 | `1` |
| 标题 | 文本 | `D{N}｜主标题` | `D1｜开场：排除万难来沙龙` |
| 来源 | 文本 | `正片 [HH:MM:SS–HH:MM:SS]｜X 分 Y 秒 / ~Z 字` | `正片 [00:00:00–00:02:11]｜2 分 11 秒 / ~685 字` |
| 核心观点 | 文本 | 一句话总结 | `周一下午排除万难来沙龙，有的是溜班出来的` |
| 内容 | 文本 | `[HH:MM:SS] 原文内容`（每句一行） | `[00:00:00] 开始录像。好了...` |
| U编号区间 | 文本 | `U0000 - U0029` | `U0000 - U0029` |
| 素材类型 | 文本 | `类别｜批次说明` | `口播素材｜10月运势` |
| 适用账号 | 多选 | 数组 | `["商学院商业号"]` |
| 状态 | 单选 | 待选/选中/弃选 | `待选` |
| 封面 | 附件 | 图片文件 | 上传的封面图片 |

### 来源字段计算规则

```javascript
// 1. 获取起止时间
const startUtter = transcript[startIdx];  // { start: "00:00:00", end: "00:00:20" }
const endUtter = transcript[endIdx];      // { start: "00:02:00", end: "00:02:11" }

// 2. 计算时长（秒）
const duration = parseTime(endUtter.end) - parseTime(startUtter.start);

// 3. 计算字数
const wordCount = utterances.reduce((sum, u) => sum + u.text.length, 0);

// 4. 格式化
const source = `正片 [${startUtter.start}–${endUtter.end}]｜${formatDuration(duration)} / ~${wordCount} 字`;

// 时长格式化
function formatDuration(seconds) {
  if (seconds < 60) return `${seconds} 秒`;
  const mins = Math.floor(seconds / 60);
  const secs = seconds % 60;
  if (secs === 0) return `${mins} 分钟`;
  return `${mins} 分 ${secs} 秒`;
}
```

- 重点词**不进表格**（2026-08-17 用户删字段）：keywords 仍由 AI 生成，仅用于字幕高亮（渲染）与阅读台黄底高亮（docx），表格无此列

- 素材类型来自批次 `manifest.orchestration.origin.materialType`，统一格式为 `类别｜批次说明`；类别只能是现场素材/口播素材/直播素材。每条选题原样复制同一个完整值，不设独立备注字段

- 账号定义：研究院星座号 = 星座/星象/命理/身心灵；商学院商业号 = 商业/人性/情感/经历
- 当前账号由批次 `ipProfile` 及 `pipeline/ip_profiles.py` 提供；每条只能选择本IP允许的一个账号，固定账号IP不得改选。
- 不设每号最低选题数或选中配额，不为了达到旧“每号15条”目标凑数。
- 按账号分组只影响展示顺序，不授权同时选两个账号；具体排序和序号以当前控制器产物为准，禁止手工重编破坏记录对应关系。

## 子命令

```
python -m pipeline.feishu_sync init [--base-token <token>]  # 幂等建表补字段（改 FIELDS 后重跑即对齐），回写 .env
python -m pipeline.feishu_sync push --job <batch-id> [--replace]  # 写行（--replace 先删旧行），stage → awaiting_selection
python -m pipeline.feishu_sync pull --job <batch-id> [--wait 30] [--poll-interval 30]
python -m pipeline.feishu_sync status --job <batch-id>     # 只读汇总 + 表格链接
python -m pipeline.feishu_sync doc --job <batch-id> [--create | --doc-token <t>] [--wipe]  # 审阅阅读台：完整稿子写入飞书文档（逐句时间轴 + 重点词高亮）
python -m pipeline.feishu_sync doc --job <batch-id> --by-account  # 按适用账号分 2 批排版（研究院/商学院各一节），自建新文档，token 记 artifacts.reviewDocGrouped
python -m pipeline.feishu_sync upload-cover --job <batch-id> --index <序号> --image <图片路径>  # 上传封面图片到表格
```

退出码：0 成功 / 1 失败 / 2 超时仍有待选（可重试）/ 3 0 选中。

## 历史手工双台等待协议（不覆盖当前V2）

**审稿双台缺一不可**：飞书文档（阅读台：完整稿子 + 逐句时间轴 + 重点词高亮 + 标题带适用账号标签）+ 飞书表格（勾选台）。
流程：doc 建阅读台 → 给两个链接 → 用户通读文档，在表格修改标题/字幕/账号并把所有行状态改为 选中/弃选（不留待选）→ 回复「选好了」→ 字幕回读 Agent 读取并编译人工终稿。
默认回读完成条件：**选中≥1 且待选==0**。如果用户明确表示“只处理当前选中项”，可由 subtitle-reader 使用 `--selected-only` 把其余待选排除在本轮计划外。
不再把审阅稿贴聊天里回复编号（仅未配置凭据时兜底）。

## 飞书表格为唯一真源（2026-08-20 用户拍板）

**表格是审稿的唯一主线**，包括：
- **标题**：用户可在表格里直接修改标题
- **字幕**：「内容」列是完整字幕（`[HH:MM:SS] 句子` 格式），用户可改错字、删行内连续文字或删整行
- **状态**：选中/弃选
- **适用账号**：当前IP允许的唯一账号；红莲老师固定塔罗卡牌号，菲一老师固定四柱八字号

**目标工作流**：push → 用户在表格改标题/改字幕/勾选 → subtitle-reader 严格回读和校验 → title-layout 固化语义分行/标黄 → 1~3条样片 → 验收 → 全量录制

**2026-08-24 修复结果**：`_pull_feishu` 已完整回读人工标题/内容/状态/账号（含清空值）；`subtitle_reader` 使用正确小时位解析并把删行编译为媒体删除区间。旧 `plan.py → render.py` 计划格式仍不得用于正式录制。

**新回读硬规则**：

- 标题、内容、状态、账号以飞书当前值为唯一真源
- 内容每个非空行必须是 `[HH:MM:SS] 文本`
- 删除行内连续文字按逐字时间删除对应音视频；删除原字幕行则删除整句音视频
- 时间戳新增、重复、倒序或无法匹配时立即报错
- 成功后输出不可变的 `subtitle-approved-plan.json`，交给 title-layout；录制 Agent 只消费后续 `render-layout-plan.json`

## 适用账号字段

- 字段存储为**多选**（type 4），业务上每条必须且只能有一个本IP允许的账号，不能同时勾两个或跨IP选账号。
- AI选题时预填，人工可在本IP允许范围内修改；**pull会把表格里的账号值读回**（尊重人工修改，清空也算），清空不代表准入校验通过。
- `init` 按当前IP配置幂等补齐选项，不用旧全局账号列表覆盖其他IP子表。

## docx 审阅阅读台（doc 子命令，必备，规格固定）

- 创建：`--create` 应用自建文档（`POST /docx/v1/documents`，实测可写），**自建后自动设「组织内所有人可编辑」**（`PATCH /open-apis/drive/v1/permissions/{token}/public?type=docx`，body `{"link_share_entity": "tenant_editable", "comment_entity": "anyone_can_edit"}`——link_share_entity 的「组织内可编辑」枚举就是 `tenant_editable`，comment_entity 枚举是 `anyone_can_edit`，别用 `tenant_editable` 会 400 校验失败；2026-08-17 用户反馈应用自建文档无权限后加的）；或 `--doc-token` 指向空白文档（分享设「组织内可编辑」即可读写，无需加协作者）；文档链接存 manifest artifacts.reviewDocUrl
- 写入目标非空时拒绝覆盖，`--wipe` 显式确认
- 布局与本地 选题审阅稿.md 一致：H1 标题 + H2 每条 + 逐句行
- **关键词高亮已去掉（2026-08-17 用户拍板）**：内容行纯文本；仅保留词义替换点标注（加粗下划线，读 sanitize-report.json）；keywords 仍由 AI 生成，只用于**渲染字幕高亮**
- 实现位置：`pipeline/topics.py` 的 `build_review_blocks` / `_mark_segments`（替换点标注）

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
