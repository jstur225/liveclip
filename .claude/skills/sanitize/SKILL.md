---
name: sanitize
description: 词义替换环节（sanitize）——平台高风险词替换：用 Claude Code 本身识别并替换风险词；替换点审阅稿加粗标注，审稿可见。
---

# 词义替换环节（sanitize）

纠错之后、选题之前的内容安全环节：把平台高风险表达替换为安全、通顺、保留原意的说法。

**必跑环节**，用 Claude Code 本身处理，不调用外部 API。

## 为什么独立于纠错

纠错是「修字」（还原原话，1:1 不变式）；替换是「改义」（故意改写）。目标相反，混在一起无法审计「哪些词被换了」。独立环节保证：替换点全部可见、词表可只重跑、时间轴不动。

## 输入

- batch-id（stage 须 ≥ corrected）
- `config/highrisk_words.json`（用户维护）：
  - `direction`：方向规则（哪些类别的词必须改）
  - `pairs`：`[{"word": 原词, "to": 替换词}]` 确定性直替词表

## 执行步骤

1. 读 manifest 确认 stage=corrected（不匹配就停并汇报）
2. 读 `jobs/<id>/semantic-source.json` 中的 utterances
3. 读 `config/highrisk_words.json` 中的词表
4. **用 Claude Code 本身处理**：
   - 通道 A：词表逐词直替（pairs 中的确定性替换）
   - 通道 B：按 direction 规则识别词表外风险词
5. 回写 `semantic-source.json`
6. 写 `jobs/<id>/sanitize-report.json`（替换记录）
7. 重写 `jobs/<id>/语义审阅稿.md`（替换点加粗标注）
8. manifest stage → sanitized

## 约束

- **只改句内 text 与 words，不动 start/end/U 区间** → 下游无感（渲染字幕改文本不改时间轴）
- 替换记录落 `sanitize-report.json`；审阅稿加粗标注替换点，用户审稿可见
- 完成后 stage → sanitized，再跑选题

## 重跑

老批次（已过 planned）补跑：`update_manifest(stage="corrected")` 重置 → sanitize → **重跑选题 → 重推表格（--replace）+ 重写文档（--wipe）**——文本变了，选题与审阅稿必须重生成。
