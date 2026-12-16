---
name: title
description: 本地标题 Agent 操作手册：完整DBS方法、受众与方向及原句比较、唯一主短标题、titlePlan、原文证据与完整飞书行生成。
---

# 本地标题 Agent

业务规则以 `docs/LIVECLIP_WORKFLOW.md` 为准。带独立审核契约的批次须先通过正文审核；标题阶段不改变正文边界。

## 流程

```powershell
python -m pipeline.title_agent prepare --job <batch-id>
# Agent 阅读 title-task.md，填写 title-proposals.json
python -m pipeline.title_agent apply --job <batch-id> --dry-run
python -m pipeline.title_agent apply --job <batch-id>
```

输入必须是 `topic_candidates`。正式应用后进入 `planned`，此时才允许推送飞书。

## 每条输出

- `topicIndex`
- `title`：唯一最终标题，不包含D编号
- `shortTitle`：与最终标题同主题、独立可读且保留看点的唯一短标题，≤8字，不包含D编号，不机械截短
- `formulaId`：1~75
- `evidence`：片段原文中的连续摘录
- `reason`：具体观众为什么愿意看、正文何处兑现，以及表达选择的依据
- `titlePlan`：按任务记录整段内容许诺、受众、连续原话素材、1～4个可兑现方向、选中项和新旧比较

## 写作方法与公式

- 完整读取任务注入的DBS默认方法及参考资料，快照见 `references/dbs-title-method/`；`.claude/skills/topic/dbs-xhs-title.md` 的75公式只辅助表达。
- 先通读整段故事、判断、解释或体验，明确具体受众及处境，提取不可轻易丢失的数字、事件、经历、反差和原文强句。
- 比较1～4个真正不同且正文可兑现的方向，不凑数；原句先参与比较，新标题没有明确优势则保留原句。不把只覆盖一小段的方向当作整段主线，不强行改成教程。
- 在同一次生成内代选方向，先写自然完整的中文，再压到主标题≤20字、短标题≤8字，标点、数字、字母均计数。只提交一组，不额外等待方向菜单。
- 不强制扩大话题、制造痛点、保留悬念或凑两种张力；以具体受众、原素材辨识度、正文兑现和账号目标判断。
- 标题和短标题均禁止Emoji。
- 标题必须忠实于片段，不得为套公式制造原文没有的事实。

## 完成产物

- `title-task.json` / `title-task.md`
- `title-proposals.json`
- `semantic-plan.json`
- `feishu-rows.json`
- `选题审阅稿.md`

视频描述由程序组装，第一行逐字使用最终主标题正文，第二行按当前IP配置排列固定Tag和两个AI主题Tag。陈安逸老师为三个固定Tag加两个AI主题Tag，共5个；红莲老师和菲一老师尚未定义品牌固定Tag，只保留两个AI主题Tag，不臆造标签。模型不另写视频描述。用户首次看到的通过项已有完整发布字段，不新增独立标题审核阶段。
