---
name: topic
description: 本地语义选题操作手册：30条候选、40秒硬门槛、完整语义边界、重复校验以及与标题 Agent 的交接。
---

# 本地语义选题 Agent

## 流程

```powershell
python -m pipeline.topic_agent prepare --job <batch-id> --target-count 30
# Agent 通读 topic-task.md，填写 topic-proposals.json
python -m pipeline.topic_agent apply --job <batch-id> --dry-run
python -m pipeline.topic_agent apply --job <batch-id>
```

输入必须是 `corrected` 或 `sanitized`，正式应用后进入 `topic_candidates`。

`prepare` 会再次检查字幕表面质量。只要存在行首标点、连续异常标点、纯标点句段或文字/时间轴不一致，就必须停止；不得以“后面再清理”为由继续生成选题或写入飞书。

## 职责边界

选题 Agent 只完成：内容价值、自然边界、语义完整、唯一适用账号、两个主题Tag、原文关键词、事实性核心观点，以及可选的原话高光范围。

选题 Agent 不生成小红书标题、不读取75标题公式、不写 `semantic-plan.json`、不生成飞书行，也不推进 `planned`。

## 完整性标准

- 开头独立可懂，不从悬空表达开始，除非必要指代已经包含在片段中。
- 开头不得落在口头重启、上一句的机械重复或只有语气词的复述上；相邻完全复述必须人工判断后再定边界。
- 中间有观点展开、论据、方法、案例进展或问答回应。
- 结尾完成结论；可直接排除语义不完整或属于下一话题的尾句。
- 40秒是入选硬门槛，不是机械扩写目标。只有相关上下文才能纳入边界。

## 高光规则

- 每条可不设高光；没有足够强的中后段原话时填 `null`。
- 高光只能选择正文中连续1~3句，实际时长不得超过5秒，不得改写或跨段拼接。
- 高光起点必须在正文第5秒以后；渲染器还会按停顿整理后的正文时间二次校验。
- 正文前5秒内的第一句、第二句不得复制到片头，避免观众误以为剪辑重复。

## 时长与数量

- 恰好30条候选
- 最短40秒，最长360秒，优先60~120秒
- 重叠率达到60%的候选视为重复，整批校验失败
- 字幕中的真实口语复述不得自动删字；需要删掉的口头重复交给后续剪辑清理，并保留真实时间轴审计。

## 发布Tag

- 每条只能选择一个账号：研究院星座号或商学院商业号。
- `aiTags` 必须恰好两个，与正文、核心观点和关键词相关，可不带 `#`；每个2~4字并优先使用2字词。
- Tag 必须低敏感、易传播；禁用“佛学”等敏感表达，避免把完整标题短语直接当Tag。
- 不要填写固定Tag，也不得与其重复：星座号固定 `#陈安逸 #星图深处 #十二星座`；商业号固定 `#陈安逸 #星图深处 #疗愈商业`。

## 产物

- `topic-task.json` / `topic-task.md`
- `topic-proposals.json`
- `topic-candidates.json`
- `选题候选审阅稿.md`

完成后交给标题 Agent：`python -m pipeline.title_agent prepare --job <batch-id>`。
