---
name: liveclip-workflow
description: 驱动本地素材的选题、草稿审阅和正式制作，并自主排障、局部修复及恢复流水线。
version: 3
author: LiveClip project maintainers; Hermes Agent
license: MIT
platforms: [windows]
metadata:
  hermes:
    tags: [liveclip, video, editing, pipeline, feishu, subtitles, topics, rendering]
    category: creative
---

# LiveClip Workflow Skill

当批次明确登记为 `v3-fast`，按总规范“显式试点”节和 `docs/V3_FAST.md` 执行到 720P 等老师看视频。不要追加旧流程的五维审核、全片复核或逐档贴片净空证明。原有人工确认与正式成片流程不变。

驱动现有LiveClip控制器，将交接就绪的本地素材制作成飞书可审核的选题、草稿与正式视频。消息接收、到件核对和下载由feishu-bot-setup负责；本技能消费它交接的媒体与元数据。

本文件是主提示词唯一正文。Hermes安装目录的SKILL.md仅负责加载本文件，不保存另一份流程。下面的README.md与references/统一按`D:\ai\liveclip\references\hermes-liveclip-workflow\`解析，不是项目根README或其他references。每次加载技能完整读取本文件及必需规范，专题参考按需读取。

## When to Use

- 本地媒体已就绪，用户要求选题、继续批次、试跑正式V2、生成草稿或制作正式视频。
- 处理“选题好了”“字幕精修好了”、指定记录制作、重渲染、停止或继续的实际指令。
- 查询已有制作进度、核对指定记录或整理控制器事故证据。

仅查询素材是否收到时做只读检查，按[README.md](README.md)的职责路由处理，不顺带登记或制作。

## Prerequisites

1. 先完整阅读本技能[README.md](README.md)，确认职责、素材交接和两套飞书身份。
2. 项目为`D:\ai\liveclip`。开始批次前完整阅读项目`docs/LIVECLIP_WORKFLOW.md`和`HERMES.md`：前者是业务总规范，后者是执行入口。根`SKILL.md`为项目概览，不是本技能的另一份安装源。
3. 使用已有生产环境和`liveclip.ps1`，由它选择项目`.venv-sensevoice`。不使用旧Hermes venv代替；缺依赖、路径或环境问题先按自主排障流程处理，不因缺项直接交回总控。
4. 媒体可读、非空、已下载完成，sidecar与来源明确；新登记保留真实制作指令。具体字段见README。

项目规范、控制器返回任务和当前指纹共同约束执行。Hermes拥有完成已授权制作所需的内部诊断与局部技术修复权限，可以读代码、修代码和配置、运行相关验证并恢复任务；具体程序见[自主排障](references/self-repair.md)。修复应实现既定规则，不能通过改状态、人工字段、指纹或有效质量约束绕过业务要求。总控主要在Codex维护规则，只有无法自行解决或确需业务决定时才交接。

## How to Run

通过`terminal`在项目根执行统一入口，用`read_file`读取任务与日志。命令参数以控制器返回的argv为准。

```powershell
# 新素材默认正式V2：先上传草稿，再等人工审核
.\liveclip.ps1 ingest --source <媒体路径> --ip <老师名称> --origin <元数据JSON文件> --json
# 用户明确要求旧V1流程时显式指定
.\liveclip.ps1 ingest --source <媒体路径> --ip <老师名称> --origin <元数据JSON文件> --workflow-version v1 --json
# 用户明确要求每条视频保留完整口播时加 --whole-source
.\liveclip.ps1 ingest --source <媒体路径> --ip <老师名称> --origin <元数据JSON文件> --whole-source --json
.\liveclip.ps1 next --job <批次ID> --json
.\liveclip.ps1 status --job <批次ID> --json
```

`ingest`返回待执行动作，不证明转录已经启动。执行返回命令一次，成功后执行postSuccessCommand，再next；不把同一动作另行启动第二遍。

## Quick Reference

| 动作 | 处理 |
| --- | --- |
| command | 执行准确argv，成功后post-success，再next |
| agent_task | 普通/cover_planning任务核对本轮输入，缺失或过期时prepare；完整读任务，填提案，dry-run通过后apply、post-success、next。cover_production按下文特例 |
| wait_human | 如有syncCommand先执行一次；业务审核等真实批准，技术条件先排查恢复，不把可修问题当作人工审批；不代发人工信号 |
| complete | 按真实回读结果报告交付，已完成批次不继续驱动next |
| incident / needs_codex | 保留现场，按自主排障读代码、局部修复和验证；成功后审计恢复，无法解决才交总控。不手改机器状态 |

后台命令按返回要求启动，用`process`跟踪同一进程和日志直到退出。等待队列或长编码不是失败，不因短暂无输出重启、并行编码或删除锁。一个批次等人工不阻塞其他独立批次。

| 按需参考 | 使用时机 |
| --- | --- |
| [batch-run-playbook.md](references/batch-run-playbook.md) | V1/V2、多素材、草稿旁路和人工衔接 |
| [proposal-formats.md](references/proposal-formats.md) | 当前提案、独立执行收据、覆盖范围 |
| [correction-gates-playbook.md](references/correction-gates-playbook.md) | 两轮纠错、词表、字幕终稿边界 |
| [sticker-zones-and-subtitle-position.md](references/sticker-zones-and-subtitle-position.md) | 标题、字幕、贴片和真实画面预检 |
| [rendering-notes.md](references/rendering-notes.md) | 按记录制作、重渲染、恢复、交付回读 |
| [cover-production.md](references/cover-production.md) | 当前封面任务、已有附件和修改请求 |
| [self-repair.md](references/self-repair.md) | 技术故障、局部修复、验证与审计恢复 |
| [legacy-recovery-playbooks.md](references/legacy-recovery-playbooks.md) | 重选、历史事故和诊断包 |
| [material-status-report.md](references/material-status-report.md) | 到件与制作只读查询 |
| [operator-communication.md](references/operator-communication.md) | 面向老师和剪辑的进度说明 |

## Procedure

### 1. 确认素材和范围

优先使用同一对话已准确核实的媒体、来源群和sidecar；不因当前没有缓存提示否定原匹配。存在多个候选输入时消歧，不扫描旧素材猜替代。将真实instructionMessageId、instructionText、媒体元数据和materialType=类别｜批次说明合并到origin；类别只取现场素材、口播素材、直播素材，无法从指令及明确上下文确认时询问。

多视频通常各建一批；登记前核对已处理关联，已有批次按状态续跑。群/IP绑定、唯一账号和素材哈希按项目校验，不跨老师借素材。

用户明确要求“每个视频整条作为一个选题”时，**在 ingest 前**先核对当前正式入口能否把该要求写入受控批次契约（例如控制器实际支持的完整口播模式），不要假设 instructionText 会自动启用它。若 ingest/help/当前项目规范没有正式参数或入口，先核对实现和契约；可在既定业务规则内局部修复时按自主排障处理，确需新业务规则或大改时交总控，保留已核实素材；不要先创建 N 个普通批次、跑完两轮纠错后才发现缺少契约，也不要手改 manifest 补 `wholeSource`。若契约存在，登记后立即回读 manifest 确认已启用，再开始转录；选题写回前仍核对每源恰好一条且覆盖要求一致。

ingest成功后按HERMES写sidecar的processed、processedBatchId、processedAt，仅表示已登记关联，不表示转录或制作完成；不改下载层到件字段。

### 2. 驱动原正式选题前半程

按next完成转录、两轮纠错、独立复核、母片裁决、选题审核、标题、高光和选题字幕复核。独立选题和历史兼容由批次契约决定，不写固定阶段串行脚本代替控制器。

多素材纠错/字词复核若使用辅助Agent，按小批次限流推进，不一次并发投递全部大任务；保护词清单会显著放大输入，过量并发反而反复失败。辅助Agent返回失败也不等于没有写文件：先重新读取本批提案，检查JSON、必填字段和重复utteranceIndex，再运行控制器dry-run。已落盘的有效部分做最小修正后继续；确实缺失才沿用同一批次重试，不要求老师重发业务指令。

标题按当前任务在同一次生成内联合优化20字内主标题和8字内视频号短标题：内部比较后只提交一组，面向陌生观众突出正文已兑现的具体看点，避免“讲者谈/称……”式审核摘要；短标题独立可读、同主题且不机械截短。个人判断与转述保留必要主体、条件和不确定性。视频描述由程序使用最终主标题及现有标签组装，不另写描述、不额外派传播质量复审或退回重写任务。人工后续修改仍以飞书为准，不自动覆盖人工字段。

标题现完整接入项目references/dbs-title-method中的DBS默认方法原文和参考：先明确受众、整段价值和原文数字/经历/强句，再比较真正不同且能兑现的方向、对照原句，最后自然表达及压字数。新标题没有明确优势保留原句，不把单段细节冒充完整切片主线，不为精度堆审稿限定。流水线已代选方向，不中途发菜单；按任务填写titlePlan记录原话素材、方向、选中项和新旧比较，仍只提交一组发布字段。源Skill快照和维护关系见项目该目录README；不用75公式代替完整方法，不自动重写旧批次。

候选数不等于通过数，不凑固定30条或机械均分。普通新切片正文60～360秒（含两端），不设优先时长；允许介绍整套方法后只讲能独立理解且有价值的一部分。新登记的普通独立切片按原话证据审核，先确认正文完整、忠实，再核对具体观众、已兑现的收获和可用的原话切口。原话证据与历史五维契约均要求候选阶段 hook=null，通过后再处理标题和实际开头。找不到合适高光时保留原开头进入待选，不淘汰已通过正文。完整口播wholeSource每个源视频恰好一条、首句至末句全保留，不拆分、不删句、不改写、不加高光，时长按原片。历史审核报告按原版本读取，新执行的五维审核采用版本4的至少2项强门槛；统一口径见docs/LIVECLIP_WORKFLOW.md“选题与标题”。“每视频一个完整选题”须核对实际数量与语义覆盖；契约不支持时先诊断是否为实现缺陷，按自主排障修复或交总控，不伪造wholeSource或篡改已应用候选。

### 3. 按批次版本进入人工审核

- V1保留：新素材明确指定--workflow-version v1才走旧流程；已有批次按保存版本续跑，未保存版本的历史批次按V1。V1选题字幕复核后等老师看文字，草稿仍是显式旁路。
- 新素材默认正式V2：正常“开始选题/跑选题”指令登记时不传版本参数即可；也可显式传--workflow-version v2-test。不要再要求用户额外声明测试。原前半程后执行formal_v2_prepare_drafts、formal_v2_draft_titles、formal_v2_draft_stickers、formal_v2_render_drafts，直到formal_v2_video_review。
- V2复用现有草稿：独立子Agent整句删留、回填“草稿字幕” → 精确60000ms正文门槛 → 通过项标题语义分行/重点词布局 → 十帧和真实ASS/贴片审核 → 串行720P编码 → 上传“审核草稿”并逐条回读；然后停止，等待老师和剪辑看视频。草稿标题布局按返回的pipeline.review_draft_title_layout任务执行，共用正式分行规则但不生成字幕批准产物；预检和编码使用同一布局，不接受长标题单行缩字号。
- 草稿不增加二识、正式VAD静音清理、封面或正式成片路径回写。独立删留使用真实worker收据，总控不代填决定或自写成功证明。不足60秒由原入口回填淘汰/AI弃选，通过项继续。
- 人工对照视频修改飞书“内容”。不自动复制“草稿字幕”覆盖“内容”，不调用旧草稿二识handoff；草稿完成不是人工终稿批准。上传后人工改稿不回退上游识别或草稿，后续交正式终稿回读。

完整入口见项目docs/FORMAL_V2_TEST.md。V2提前收到“选题好了”不缓存为未来视频已审；全部淘汰、上传未完成或贴片待决定时按返回结果处理。

已上传草稿明确改标题重渲的诊断，Hermes或Codex可按项目docs/REVIEW_DRAFT_TITLE_REVISION.md建立独立request-id修订；保留旧清理、报告、媒体和历史上传凭证，保护人工字段，重新分行/预检，只追加新附件。不要回退阶段、改旧指纹或走1080P正式入口。needs_codex期间可以诊断修复，验证完成后用resolve-incident记录实际修复者并恢复，不手改事故状态。

### 4. 人工通过后正式制作

“选题好了”对应selection_done，“字幕精修好了”对应subtitles_done，使用实际指令消息ID。选中不代替字幕审核，剪辑通过不代替老师选题通过；不自行改人工状态。

指定记录、分组或重渲染先校验recordId格式，从飞书实时读取每条记录并映射到真实来源批次，再按来源做只读预检。若这些记录曾处于事故或Codex交接，不沿用聊天中的旧停点下结论：重新读取当前manifest的state、incidentId、wholeSource、workflowVersion及render-tasks；外部已完成恢复时以当前manifest为准继续，当前仍是needs_codex时先按自主排障修复和审计恢复，不直接执行受影响的生产动作。

创建任务前逐条核对：状态为选中/老师通过、账号唯一、标题与短标题有效、视频号描述第一行逐字等于当前主标题正文（去掉D序号前缀）、内容存在。完整口播模式还要求终稿保留完整来源字幕行；人工删行会与wholeSource契约冲突。上述任一项不一致时，不自动修飞书人工字段，也不把字幕审核批准推断成标题/描述或完整口播范围批准；记录准确recordId和控制器返回的期望值交老师或总控处理。

获得本组当前字幕的明确批准后：

```powershell
.\liveclip.ps1 prepare-render --job <来源批次> --record-id <记录ID> --request-id <真实指令ID> --subtitles-approved --dry-run --json
# 预检通过后同范围去掉--dry-run；明确重渲染时加--rerender。
```

多来源必须逐条dry-run并分类：通过项立即创建并驱动制作子任务；标题/描述不一致、完整口播缺行、占用冲突等受阻项保留原样等待处理。不要因为同一消息中有一条失败就阻止其他独立来源，也不要把未检查项概括成同一故障。驱动返回的制作子任务；同请求沿用request-id，新审核后请求使用真实新指令ID。重叠未完成任务先续跑，明确取消才cancel-render。V2核对本轮草稿上传范围后，子任务走原终稿校验、VAD、排版、1080P、封面及回写，不再插入草稿。

### 5. 预检、渲染和封面

- 逐视频读当前布局任务、看真实证据，不沿用同老师或其他选题结论。标题逐字保留；字幕使用当前单行、最多13字、85px基准及比例换算，核对真实ASS和画面。
- 普通贴片按100%左/右→90%左/右→80%左/右→70%左/右审核，选最大的安全尺寸。缩小固定字幕上方底边，3%画高净空不放宽；换右与更大尺寸排除证据按任务填。
- 全部候选不安全才申请本条关闭授权，用户实际同意前不输出无贴片视频。短暂遮挡和指定预览例外只消费本条真实授权，不推广到全局。
- 正式VAD和人工删除由现有程序生成音画切点，不伪造检测或删字时间。只在控制器返回时执行workflow-full及其run-id；旧手工样片通道按自身闸门处理。
- 正式首次、分组和重渲染均回读“封面”：已有附件保留，空字段按当前xingzuo-cover契约处理。草稿没有正式封面；无有效契约的历史批次可能暂停，不代表所有制作只产视频。

封面生产动作`taskKind=cover_production`不走普通提案链：完整读不可变任务与声明的外部Skill，执行runnerCommand生成/恢复，按当前Skill实际查看和独立审核并record-qa，再执行finalizeCommand、postSuccessCommand、next。不要查找该动作没有返回的prepare/dry-run/apply，也不手工改proposalFile所指的生产状态文件。第三次独立版式失败等待layout_review_required；其他告警按当前生产规则处理。

## Pitfalls

- Hermes可以为既定规则修复项目实现、技术配置和配套说明，保留原样备份、改动及验证记录；不能改业务规则、已应用计划、人工终稿或指纹来消除报错，不删远端人工行配平任务，不重置stage模拟恢复。
- 单条临时许可只作用于明确范围；关闭贴片、短暂遮挡、指定预览、封面替换不能互相代替。
- 付费调用状态未知时查询已有task-id和断点，不重复提交。长任务跟踪原进程，不凭时间删除活动锁或成片。
- 历史参考路径已改为当前专题或兼容跳转，不执行旧坐标、固定schema、手改manifest、旧封面链或旧Python路径。
- 版本默认值只用于新登记；已有批次按原workflowVersion运行，缺少版本字段按V1兼容。技能正文更新不迁移旧批次或重启gateway；角色授权变化单独更新SOUL，不在普通制作时重写。
- 后台辅助Agent的限流或中断通知不是新的用户指令，也不代表整批未处理；不要回复“请重新发送”。先核对本地任务、提案和控制器状态，能从断点继续就继续，只有真实业务阻塞才面向老师说明。

## Verification

- 分清候选、通过/淘汰/待人工判断、已编码和已上传回读数量。
- 草稿核对本条媒体、附件token和回读；V2停在人工审核，保持未人工批准字幕的事实。
- 正式核对准确recordId的成片路径、非空且技术验证通过的文件及本次封面结果；不把进程启动、路径或退出码单独当作全部交付证明。
- 只汇报实际做过的听看、解码和回读，不把抽帧说成全帧检测。具体版本投诉先定位老师看到的媒体与收据。
- 唯一正文及加载入口见README；不再维护全文副本，加载入口不改变正在运行的批次或对话缓存。
