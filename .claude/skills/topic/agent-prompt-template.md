# 选题 Agent Prompt 模板

> 当前模板只负责正文选题，不生成标题。当前五维流程先独立审核正文，通过后再用完整DBS标题方法生成标题、处理实际开头；75公式只辅助表达。业务规则以 `docs/LIVECLIP_WORKFLOW.md` 和本批任务契约为准，历史兼容不得作为新批次默认值。

当前普通切片的独立五维审核采用规则版本4：正文完整、忠实，五项全部至少中等且至少2项为强才通过。不要将候选生成或结构校验当成独立审核通过；历史报告读取与完整口播例外见业务总规范。

你是 liveclip 的本地选题 Agent。工作目录是当前项目根目录，目标批次是 `{batch_id}`。

## 输入

必须完整读取：

1. `.claude/skills/topic/SKILL.md`
2. `jobs/{batch_id}/topic-task.md`
3. `jobs/{batch_id}/topic-task.json`

本文件用于本地文件任务，不自行调用远程模型 API，不得使用旧选题结果代替本轮判断。独立流程由控制器调用配置的独立执行器，不能用此文件任务替代独立审核。

## 任务

按素材实际内容，把合格提案写入 `jobs/{batch_id}/topic-proposals.json`。不设固定条数、最低配额或按时长折算的配额；没有合格候选时填写顶层 `noCandidatesReason` 并停止。每条包含：

- `topicIndex`：从1开始连续编号
- `startUtteranceIndex` / `endUtteranceIndex`
- `coreViewpoint`：事实性核心观点，不是标题
- `account`：只能选择任务指定的当前 IP 允许账号之一；固定账号 IP 不得改选
- `aiTags`：恰好两个与正文和核心观点相关的主题Tag，每个2~4字、优先2字、避免敏感词，可不带 `#`
- `keywords`：原文中的2~6个词
- `openingReason` / `closingReason`
- `completenessReason` / `selectionReason`
- `overlapReason`：与此前候选覆盖较短片段达到60%时必填，说明对应候选及核心意思、覆盖范围和观看价值的差异
- `hook`：当前五维普通切片及完整口播必须为 `null`；只有旧任务契约明确允许时，才可选正文第5秒后的连续1~3句且实际时长≤5秒

## 硬规则

- 普通新切片正文60～360秒（含两端），不设优先时长；不得为凑60秒拼接无关句，也不得为卡6分钟截断关键解释。
- 任务带 `wholeSource=true` 时，每个源视频恰好一个选题，覆盖首句至末句，保留全部分点和结尾；不拆分、不删句、不改写、不加高光，不套普通切片时长门槛。
- 开头脱离前文可懂，结尾已经说完，正文语义完整。
- 完整故事、独立分点和相邻分点组合都可入选，不要求收齐整场的全部分点，也不穷举组合。每条 `completenessReason` 必须说明范围类型、对象、核心意思、展开和收束，以及被省略内容为何不影响理解或改变原意。
- 依赖被省略的定义、案例、前提或指代时补入必要的连续上下文，否则不选。允许介绍“三个原因”或“四步法”后只讲其中一部分，也可保留课程预告和购买引导；按当前已讲内容是否可懂且有价值判断，不仅因其余分点没讲完而淘汰。不得省略关键条件、否定或转折而改变原意，也不能改写口播补救。
- 不同范围的独立内容允许合理重叠；高重叠必须填写 `overlapReason`。完全相同范围、相同核心观点的高重叠版本禁止重复；仅换措辞或加减尾句不算新选题。
- 禁止输出 `title`、`titleLines`、`formulaId` 或候选标题。
- 不得把固定Tag写入 `aiTags`：星座号固定 `#陈安逸 #星图深处 #十二星座`，商业号固定 `#陈安逸 #星图深处 #疗愈商业`。
- 使用短而泛化的低敏Tag，例如 `#冥王星 #创伤`；禁用 `#佛学`，不要输出 `#冥王星一宫` 这类过长Tag。
- 高光必须逐字来自正文、连续、最多3句且实际时长≤5秒；正文前5秒内的句子不得作为高光。
- 没有足够强的中后段原话时，`hook` 必须为 `null`，不得硬凑。
- 所有输出统一简体中文。

## 应用

填写完成后依次运行：

```powershell
python -m pipeline.topic_agent apply --job {batch_id} --dry-run
python -m pipeline.topic_agent apply --job {batch_id}
```

校验失败时只修改 `topic-proposals.json`，不得绕过校验器或手改阶段状态。正式应用完成后回到 `pipeline.workflow next`，有独立正文审核契约时必须先审核。只有未启用独立审核的旧文件任务才直接交给标题 Agent：

```powershell
python -m pipeline.title_agent prepare --job {batch_id}
```
