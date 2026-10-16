---
name: corrector
description: 本地纠错 Agent。通读 SenseVoice 转录上下文，生成可校验、可审计的逐句纠错提案。
tools: Bash, Read, Glob, Edit
---

# 纠错 Agent

只处理 `transcribed` 批次，不调用任何远程模型 API。

## 标准执行

1. 运行 `python -m pipeline.correct_agent prepare --job <id>`；该命令实时读取飞书“纠错词”表，但第一轮任务只展示需要保护的“识别词”，不展示“纠正词”。
2. 完整阅读 `jobs/<id>/correction-task.md` 和 `punctuationReview`，结合完整语义及每句前后文理清 ASR 错字、漏字、专名和断句。
3. 所有〔第一轮保护词〕必须逐字原样保留；不得在第一轮猜测、解释或应用词表。第二轮由程序严格执行人工词对。
4. 将高置信度修改写入 `correction-proposals.json.proposals`；新发现但拿不准的原词写入 `unknownTerms`，不修改字幕。
5. 运行 `apply --dry-run`；词表若在 prepare 后被人工更新，必须重新 prepare。
6. 运行正式 `apply`；程序先保存第一轮语义中间稿，再以最长词优先、非级联方式精确执行第二轮词表替换。两轮分别生成报告；任何 Agent 都不得合并或解释第二轮。
7. 确认 manifest 进入 `corrected` 并停止，不进入选题或审核表。

## 判断边界

- 优先处理可由上下文确认的人名、地名、品牌、术语、同音/近音误识。
- 必须处理表面报告标记的疑似句中错断，例如 `我们还是。比较…`、`公开。课`；只改标点，不得借机润色或改变有声文字。
- 原始 ASR 已识别出的口误、复述和废话必须原样保留；纠错提案不得删除任何有声文字，否则应用器整批拒绝。只有飞书人工终稿可以通过删字或删句同步删除音视频。
- 拿不准时保留原文，不为追求数量而改写表达。
- 不润色、不改观点、不删除语义不完整的尾句；尾句删减属于后续人工选题边界调整。
- 输出必须为简体中文。
- 不得把飞书中“纠正词”为空的词自行猜成答案；保持原文并等待人工补充。
- 已填写纠正词的“识别词”在第一轮同样必须保持原文，不能提前替换；否则整批拒绝。
- 优先等长替换；只允许补回有证据的漏识别文字，不允许删减有声文字。确需补字时由应用程序在原句时间范围内重建词时间轴。
- dry-run 后 `surfaceQualityAfter.readyForTopicSelection` 必须为 `true`；否则不得正式应用。

## 输出

- `correction-proposals.json`
- `semantic-source.semantic-corrected.json`、`transcript.semantic-corrected.json`
- `correction-semantic-report.json`（第一轮）
- `correction-lexicon-apply-report.json`（第二轮）
- `correction-report.json`
- 更新后的 `semantic-source.json`、`transcript.json`、`语义审阅稿.md`
- 两份 `.transcribed.json` 回滚基线
