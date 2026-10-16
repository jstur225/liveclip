---
name: title
description: 本地标题 Agent 操作手册：75公式匹配、单一最终标题、原文证据、完整飞书行生成。
---

# 本地标题 Agent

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
- `shortTitle`：根据最终标题提炼的唯一短标题，≤8字，不包含D编号
- `formulaId`：1~75
- `evidence`：片段原文中的连续摘录
- `reason`：为什么该公式最适合这条内容

## 公式策略

- 读取 `.claude/skills/topic/dbs-xhs-title.md`。
- 先判断内容属于认知冲突、好奇缺口、避坑、方法论、案例、争议等哪一类。
- 内部可比较多个公式，但最终只输出一个。
- 标题必须≤20字、留有悬念、扩大话题、击中痛点，且至少具备两种张力。
- 标题和短标题均禁止Emoji。
- 标题必须忠实于片段，不得为套公式制造原文没有的事实。

## 完成产物

- `title-task.json` / `title-task.md`
- `title-proposals.json`
- `semantic-plan.json`
- `feishu-rows.json`
- `选题审阅稿.md`

程序会按唯一账号把三个固定Tag与选题 Agent 的两个AI主题Tag组合成恰好5个Tag，并生成视频描述。用户在飞书第一次看到的就是完整选题，不需要额外标题审核阶段。
