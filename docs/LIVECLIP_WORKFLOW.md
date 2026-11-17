# liveclip 剪辑流程规范

本文件是 liveclip 的业务流程、质量门槛和运行规则唯一总说明。README 只负责导航，`HERMES.md` 只负责解释外部执行器怎样调用。两者与本文件冲突时，以本文件为准。

## 1. 边界与真源

liveclip 负责素材登记后的确定性编排和内容生产，不负责安装或部署 Hermes，不监听飞书群，不配置事件订阅、Webhook 或系统服务。

- `jobs/<batch-id>/manifest.json` 是机器阶段、运行编号、断点和异常状态的唯一真源。
- 飞书选题表里的人工标题、“视频号短标题”、“视频号视频描述”、字幕内容、适用账号和选题状态是内容唯一真源。
- “批次进度”表只是批次状态云端镜像；“制作进度/进度说明”是逐条机器进度镜像。
- 状态同步只能字段级增量更新，绝不整行覆盖人工内容。

### 历史批次收尾

- 已由人工交付并核对飞书成片、封面的历史批次可补齐 `stage=completed / orchestration.state=completed`，通过 `closure` 保存依据、原状态及审计位置；不会伪造新的渲染或封面生成回执。
- 已弃选、被替代、重复登记或仅用于测试的批次使用 `orchestration.state=archived`。保留原 `stage` 与全部历史产物，`closure` 记录归档原因和替代批次；这表示不再制作，不表示该旧批次本身交付过成片。
- 当前飞书无对应记录、也无法证实已取消的历史批次使用 `pending_review`，等待业务确认。它不代表仍在转录、渲染或高光审核；普通 `next`、人工信号和 `retry` 均不会自动重启。
- 已收尾和已归档记录不会因旧源路径、旧转录缺陷或重复人工信号再次启动生产。新的重测仍必须通过显式的单条重测流程发起，不能直接复活已归档事故批次。
- 飞书选题“状态”、标题、字幕、账号、成片路径和封面附件保持人工真源。历史收尾只更新本地机器状态及飞书制作进度、说明和批次镜像；原 manifest 与异常记录修改前留存审计副本。

### 多 IP 隔离

剪辑逻辑共用一条流水线，但每个批次在登记时固定一份不可变 `ipProfile`，后续账号、飞书子表、贴片和封面写真均从该快照路由，禁止跨 IP 混用。当前配置：

| IP | 飞书选题子表 | 适用账号 | 贴片与封面素材 |
| --- | --- | --- | --- |
| 陈安逸老师 | `tblaByiGJHDIXDFY` | 研究院星座号 / 商学院商业号 | `素材/陈安逸老师素材/` |
| 红莲老师 | `tblkCqUB41lZhCiF` | 塔罗卡牌号（固定） | `素材/红莲老师素材/`（10 张已批准写真） |
| 菲一老师 | `tblgyyATKg9C2gWK` | 四柱八字号（固定） | `素材/菲一老师素材/`（1 张专属贴片、14 张已批准写真） |

历史 manifest 没有 `ipProfile` 时只按陈安逸老师兼容读取，不自动改写。新批次必须在 ingest 时确定 IP；同一批次中途不得换老师或换选题子表。

飞书群与 IP 的机器路由统一维护在 `config/ip-routing.json`。已登记群以 `origin.chatId` 为最高优先级自动锁定 IP；显式 `--ip` 与群绑定冲突时必须拒绝创建批次。当前 `oc_454df2528b272c9e8b5315c726b39306` 固定为陈安逸老师，`oc_312d5ee8680f8f3072fd1ac0421fdfd5` 固定为红莲老师，`oc_ebbbd6fc3fb51de05e783569cdfbe76a` 固定为菲一老师。

## 2. 素材下载与目录

群附件由 Hermes 已有飞书连接下载，项目不直接监听群消息。下载后调用：

```text
.\liveclip.ps1 ingest --source <本地文件或目录> --ip <陈安逸老师|红莲老师|菲一老师> --origin <JSON消息元数据> --json
```

`origin` 建议包含 `messageId`、`chatId`、`senderId`、原附件名、消息时间和下载时间，同时包含：

- `instructionMessageId`：要求下载/跑选题的指令消息 ID
- `instructionText`：老师的指令原文
- `materialType`：唯一素材字段，格式为 `类别｜批次说明`；类别只允许 `现场素材`、`口播素材`、`直播素材`。示例：`现场素材｜0808武汉沙龙`、`直播素材｜0807开营`、`口播素材｜10月运势`

`--origin` 既支持完整 JSON 字符串，也支持素材旁的 JSON 元数据文件路径；使用文件路径前必须先把上述指令信息合并写入该文件。标题环节把同一批次的完整 `materialType` 原样复制到全部选题行和飞书“素材类型”文本字段，不再拆分独立备注。凭据、访问令牌和完整授权头禁止写入 origin。

飞书“来源”统一为`时长丨时间段丨母片名称`，派生重跑时追加`｜母批次 <原批次ID>`。例如`3分钟丨33:37–36:04丨IMG_3951.MOV｜母批次 b20261103_110704_9b9fa07e68a5`。时长按正文原时间范围计算：满一分钟按分钟向上取整，不足一分钟显示秒；时间段精确到秒，跨小时保留小时位。母片名称优先取origin.originalFilename，缺失才取sourcePath文件名。一个素材可有多个选题批次；母批次记录派生关系，首次处理不强加母批次后缀。

```text
素材/                         可选的原始附件落盘目录
workspace/raw/               素材登记索引
jobs/<batch-id>/             本批机器状态、中间产物、审计和日志
jobs/<batch-id>/out/         未发布的批次成片
jobs/<batch-id>/covers/      封面终稿
out/YYYY-MM-DD/<batch-id>/   已发布成片（先按批次创建日期归档；单条重测再追加 `<retest-id>/`）
```

素材不复制进 job；manifest 保存绝对源路径和输入指纹。移动或替换源文件后必须重新登记，不能沿用旧指纹。

## 3. 统一控制协议

Hermes 循环调用：

```text
.\liveclip.ps1 next --job <batch-id> --json
```

| 动作 | 含义 | 成功后的处理 |
| --- | --- | --- |
| `command` | 执行确定性命令 | 运行 `postSuccessCommand`，再调用 `next` |
| `agent_task` | Agent 阅读任务并填写提案 | prepare → 填提案 → dry-run → apply → reconcile → next |
| `wait_human` | 到达人工等待节点 | 停止，等待指定群命令 |
| `complete` | 成片及本次需要的封面均已回写 | 按 `replyText` 回复群，结束主动执行 |
| `incident` | 非预期异常 | 停止，诊断包交 Codex |

JSON 必须包含 `schemaVersion`、`action`、`batchId`、`state`、`step` 和 `replyText`。命令使用 `argv` 数组传递，调用方不得拼接未经转义的 shell 字符串。

## 4. 跑一轮素材

正式运行环境为新登记批次启用独立选题和母片字幕裁决。历史批次按各自 manifest 中的契约执行。配置与验证见 [独立选题与逐条审核 v1](ISOLATED_TOPIC_PIPELINE.md)。

```text
素材校验 → SenseVoice 全片转录 → 上下文纠错和独立漏错复核
→ Paraformer 独立全片二识 → 按源时间对齐并裁决母稿
→ 独立选题与正文审核 → 通过项完成标题和原音高光 → 飞书待选
→ 选题字幕精查，必要时定点重识别 → 回填确定修正和待核听项
→ 老师二审选题 → 人工确认字幕终稿 → 按批准集合制作
```

开启新版的批次在完成字幕精查后等待老师决定选中或弃选。收到原有“选题好了”后冻结制作集合。旧高光任务只用于旧流程。

### 转录

首轮 ASR 是 SenseVoiceSmall + FSMN-VAD。转录入口统一简体中文，输出 `semantic-source.json`、`transcript.json` 和审阅稿，成功阶段为 `transcribed`。带 `motherSubtitleAdjudication` 的批次在选题前做本地 Paraformer 全片二识和母片裁决。仅带旧 `subtitleRecheck` 契约的批次在选题后做二次识别，结果单独存放。禁止静默切换首轮 ASR、缺模型时下载未批准模型、把源素材拷入仓库发布区。

### 纠错

`correct_agent prepare` 生成第一遍上下文任务；Agent 只填写 `correction-proposals.json`。飞书纠错词表每批重新读取，空纠正词保持原文。先 dry-run 再 apply；应用前备份转录基线，记录前后指纹和逐项审计。禁止无证据改写语义、批量润色口语或跳过未知词审计。自动纠错不得删除任何已识别的非标点字符：口误、复述和废话必须原样进入人工终稿，只有人工删字或删句才能同步产生音视频删除区间。

第一遍应用后，控制器必须进入 `correction_audit_agent` 的独立第二遍，不能直接开始选题。第二遍只检查字词语义漏错，不再以纯标点清理为主要目标；必须逐窗标记 `lexicalReviewComplete=true`，并检查同音/近音、领域术语、成语固定搭配、数字夹杂和语义角色。飞书已经批准的识别词是硬门禁：预览字幕中只要仍残留一处，dry-run 就失败。只有 `correction-audit-report.json` 写入成功，`corrected` 阶段才允许进入选题。

共享同一纠错词表的批次，纠错准备、首轮应用和独立漏错复核必须按批次串行执行。一批正式应用新增待确认词后，即使纠正词仍为空，也会使其他未完成任务的词表指纹过期。下一批执行前应归档过期任务和提案，正常重新 prepare，按新保护词及完整上下文复查提案，再重新 dry-run；不得只修改指纹或忽略空纠正词的版本变化。此前已准备但尚未复核的任务，应在前一批两遍纠错全部应用完成后再刷新，不要提前批量刷新。

### 选题与标题

选题 Agent 判断内容价值和自然边界，不写标题。先识别完整故事或论述，再判断其中是否有可独立成立、观看价值不同的分点；保留背景、展开和收束，符合时长的完整故事按实际长度保留，整体超过6分钟时只选能独立成立的分点或相邻分点组合。选题数量由实际合格内容决定，不设固定条数、最低配额或按素材时长折算的配额；兼容参数 `--target-count` 已废弃并忽略。没有合格候选时填写 `noCandidatesReason` 并停止，不得凑数；空候选不会推进标题环节。新选题单条正文1～6分钟（含两端），1分钟是下限而非目标，正文不能跨越不连续语境拼接；允许片内不超过5秒的连续原话高光前置再接回正文。每条必须且只能选择一个当前 IP 允许的发布账号；红莲老师固定为“塔罗卡牌号”，菲一老师固定为“四柱八字号”，不得填写其他 IP 的账号。每条另提交两个与正文、核心观点和关键词相关的主题 Tag。每个 AI Tag 限 2～4 字并优先使用 2 字词，必须低敏感、易传播；禁用“佛学”等敏感表达，避免把完整标题短语直接作为 Tag。

语义完整以当前片段能独立讲清一个意思为准，不要求包含整个故事或全部分点。完整故事、独立第1/2/3点、相邻第1+2或第2+3点等范围均可能入选，但必须分别检查对象、核心意思、展开和收束；不得机械枚举组合。`completenessReason` 必须说明本条属于整体、独立分点还是相邻分点组合，以及省略内容为何不影响理解或改变原意。依赖被省略的定义、案例、前提或指代时应补入连续上下文，否则不选；开头承诺“三个原因”却只保留一个不算完整，不能改写口播补救，也不能省略关键条件、否定或转折。

不同范围的独立内容允许合理重叠，不再单凭60%覆盖率淘汰。达到该覆盖率时，后提交的候选必须用 `overlapReason` 指出与哪些候选的核心意思、覆盖范围和观看价值不同；完全相同范围、高重叠且核心观点相同的版本仍禁止重复。仅换措辞或加减尾句不算新选题。程序只校验结构、边界和差异说明等契约，不能证明语义质量，也不代表独立内容审核已经通过。

`pipeline.workflow` 的通用 `agent_task` 只提供文件交接和命令，不创建模型会话、不强制上下文隔离；旧任务内的80句窗口也只是阅读组织，不是独立子会话。开发模式通过专用独立执行器的 `command` 接入，现状、上下文容量与审核约束见 [Agent 会话与上下文边界](AGENT_CONTEXT_DESIGN.md)。

标题 Agent 每个候选只提交一个不超过 20 字且不含 Emoji 的标题，以及一个根据标题提炼、不超过 8 字且不含 Emoji 的短标题。标题事实必须能由正文支持，不能加入正文没有的数字、身份、因果或结论。程序按 IP 与账号组装发布 Tag：陈安逸老师仍将两个 AI Tag 与三个固定 Tag 组合为 5 个；红莲老师与菲一老师的品牌固定 Tag 尚未定义，当前只保留两个有正文证据的 AI Tag，不臆造品牌标签。视频描述第一行为无 `D序号｜` 前缀的标题正文，第二行为按固定 Tag、AI Tag 顺序排列。

只有选题、标题、短标题和视频描述均完成后才生成完整飞书行，阶段进入 `planned`。人工后续修改标题时，系统不自动重写短标题和视频描述；终稿回读会硬校验短标题非空且不超过 8 字、视频描述第一行与最终标题一致。短标题语义和封面文案仍须真人确认。

### 飞书推送和高光

初始逐条制作进度是“待老师选题”，说明为“选题已生成，等待高光审核和老师选题”。高光每条必须选择正文第 5 秒后的连续 1～3 句且跨度不超过 5 秒，或明确使用正文前 5 秒。它只能增量写“高光片段”，并在写后回读。

完成后群回复选题数量、batch-id 和飞书链接，进入 `wait_human: teacher`。

## 5. 人工选题节点

### 同素材的正常多轮选题

同一批次素材允许多次完整选题；已推送选题不是永久禁止重选的条件。老师授权后，执行器使用 `workflow reselect --job <batch-id> --request-id <稳定指令/操作编号> --reason <要求> --json`，无需升级为事故或再请 Codex。相同 request-id 幂等；`--dry-run` 预览，`workflow rounds --job <batch-id> --json` 只读查看版本。

每轮共享原始素材、转录和已完成的两遍纠错；新轮只重启选题及其下游。正式切换将旧候选、标题、计划、高光、飞书记录关联、远端人工审阅快照及切换前后 manifest 存入 `topic-rounds/r<轮号>-<id>/`，保留已有 incidents/topic-revisions 等历史审计。manifest 为当前轮机器真源：归档前轮后轮换 run-id，stage 从 corrected 启动新轮，原转录/纠错产物不改写、不冒称重新完成。

旧远端记录保持原样。第一轮沿用原 batch-id 作为“批次”记录键，新轮使用 `<batch-id>__r0002` 等键；本地逻辑 batch-id 和源素材不变。所有当前轮飞书查询、写入和人工选择路由使用当前记录键，各轮 D序号不会混合。新候选、标题、计划、高光任务及提案绑定 topicRoundKey，不能仅凭相同字幕指纹复用旧轮内容。切换后须重新完整审阅，数量按合格内容决定，不继承历史数量。

已冻结生产集合、已批准字幕/制作产物、远端已制作记录或当前异常/暂停，才属于需要先处理的具体冲突。普通远端待选行（包括人工改字）可保留在旧轮，不必删除。重选只读取远端；读失败/并发改动时未切换，不能无条件删改人工行。切换用本地日志和原子 manifest 提交，提交前中断恢复旧轮，提交后中断完成已有切换；重试使用同一 request-id，控制器在恢复结束前不推进其他步骤。此正常能力不替代 `topic_agent revise` 的受限事故修订。

老师完成选择后：

```text
.\liveclip.ps1 signal --job <batch-id> --event selection_done --event-id <消息ID> --json
```

- 至少一条“选中”，否则停止。
- 选中项被冻结为本轮生产集合，制作进度改为“待真人剪辑审字幕”。
- 其余项保持人工原状态，允许稍后制作；不因本次未选择而自动弃选。独立制作任务承接过的记录不被整批进度重置。
- 此兼容整批任务的后续渲染、封面和回写只接受本次锁定集合；分组与重渲染使用独立制作任务。

锁定时保存准确 record-id 集合；后续终稿回读只接收这些记录。后来新增的选中项不进入已有任务，已锁定记录取消选中则停止。历史只有 selectedIndexes 的批次按原序号集合兼容，但缺失或重复时拒绝扩大范围。

## 6. 真人字幕精修节点

新登记的独立选题批次在本节点前增加通过片段的音频二次识别。独立确认后，明确的错字直接修正到 `内容`，关联高光文字同步更新；已有的 `ai字幕疑点` 字段只保留无法确认的项目。识别或表格回写失败时保留待处理状态并允许重试。执行方式与真实批次验收要求见 [字幕二次识别计划](AI_SUBTITLE_RECHECK_PLAN.md)。

真人剪辑在飞书精修选中项的标题、字幕和账号。完成后：

```text
.\liveclip.ps1 signal --job <batch-id> --event subtitles_done --event-id <消息ID> --json
```

未指定记录集合的兼容批次信号具备语义幂等性：同一消息 ID 重复、或同一业务信号换消息 ID 重复，
均不得再次改变飞书或批次状态。过期、乱序信号应记录为 `ignored` 并返回当前等待
节点，不得作为系统事故生成诊断包。

```text
飞书终稿回读
→ 字幕严格校验
→ 标题排版
→ 无语音停顿检测
→ 老师介绍贴片固定布局
→ 直接整批渲染
→ xingzuo-cover 结构化封面方案
→ 自动生图、视觉质检与最多三次生成
→ 飞书附件上传与回读
→ 批次完成
```

### 终稿回读

只读取冻结的已选中项。标题、内容、账号、状态从飞书重新拉取，不能沿用本地旧值。每行字幕格式为 `[HH:MM:SS] 文本`；解析失败、时间戳无匹配、顺序异常、记录缺失或多出都必须停止。

人工删字幕即删对应素材。整行删除移除整句区间，行内连续文字删除移除对应逐字区间。等长修改保留时间戳；人工终稿不新增或调换有声内容。输出 `subtitle-approved-plan.json` 和读回报告，阶段为 `subtitle_approved`。

### 标题排版

标题去掉 `D<序号>｜` 管理前缀后，由程序先确定行数：竖屏1～8个有效字符固定单行，9个及以上固定双行，横屏固定单行。标题布局 Agent 只能决定双行时的语义切点和标黄词，不能改变任务给定的 `requiredLineCount`；双行每行至少4个有效字符且字数差不超过3，不得拆开固定词组。每行独立实测约占画布宽度 80%±1%，字号允许不同；字号上限按画布宽度同比缩放，标题安全区底线竖屏为画面高度 38%、横屏为 50%，避免低分辨率横屏把宽度目标和垂直安全区错误绑定。只标一个 2～8 字完整重点词，不能标问句尾巴、标点或跨行词组。拼接后必须逐字还原飞书标题。

### 整批渲染

标题排版后、正式渲染前，控制器先返回 `pipeline.speech_activity` 命令。该命令先使用批准的 FSMN-VAD 模型判断人声活动，再使用真实波形精修停顿边界并聚合被不超过 100ms 短杂音打断的低能量片段，生成 `speech-activity.json`，只做检测和审计，不生成成片。只有得到 VAD 佐证、聚合后连续无人讲话严格大于 1000ms 的区间，整段音频和对应画面才进入删除计划，不保留 400ms 气口。全局阈值仍为严格大于 1 秒，不能把单个 0.4～0.6 秒气口独立删除。衣物摩擦、动作声和底噪不等于讲话；“嗯、啊”等真实人声不会被这一层自动删除。

飞书人工终稿批准的是文字及其对应的真实发声，不是 ASR 给整句分配的完整时间框。`sourceSpans` 可能把短句均匀拉伸到老师动作停顿中，因此不得再用整个 `sourceSpans` 覆盖自动无语音结论。无语音候选与字幕时间框重叠时，只保护 `speech-activity.json` 中 FSMN-VAD 已确认的人声小岛及其前后各 150ms 起音/尾音边缘；从候选区间扣除这些小岛后，每段残余静音仍严格大于 1000ms 就删除。老师明确删除的字句仍按人工删除同步移除音画。

人工删字或删句会改变最终时间线，因此渲染器还必须执行拼接接缝复检。人工删除句首重复词时，字符比例时间只作为初始位置；系统在随后 600ms 搜索窗内寻找低能量区，并从该低能量区尾部保留最多 150ms 的自然前摇。正文内部切口仍使用 20ms 音频淡入淡出，但句首删词后的淡入必须发生在保留的低能量前摇内，不能压住后一次正确表达的辅音起音；视频仍同步硬切，不生成画面、不补帧，也不恢复被人工删除的有声内容。对每个人工媒体删除区间，计算前一个保留词末尾到删除起点、以及删除终点到后一个保留词开头的两侧无语音残留；两段在拼接后合计严格大于 1000ms 时，将删除边界扩展到相邻保留词边界并保留 0ms。人工删除与已确认无语音区间之间不超过 150ms 的无语音残留片段也直接并入删除区间，避免动作闪帧。恰好 1000ms 不处理，且所有扩展都必须有声学无语音证据。

所有不超过 150ms 的残留岛桥接都不得穿过 FSMN-VAD 已确认的人声小岛。人工句首删字属于另一条边界规则：低能量谷建议切口不得越过第一个保留字对应 `sourceSpans` 的起点，必须记录原建议切口、最终切口和受保护文字；该钳制只约束人工删字边界，不得反过来豁免字幕时间框内部的长动作静音。

渲染计划必须对每个无语音候选记录时长守恒账目：`候选时长 = 实际删除时长 + 已确认人声保护时长 + 不足1秒而放弃的残余时长`。任何无法解释的差额都必须在渲染前失败。审计字段为 `noSpeechReconciliation`，不得恢复旧 `approvedAudioProtection` 的整段字幕优先语义。

媒体删除穿过一条保留字幕时，渲染器必须把该条完整人工终稿重新映射到剩余语音区间，禁止按旧 ASR 字词中点过滤字符。正式渲染前逐条校验正文字幕去标点后的字符序列与人工批准文本一致；除人工明确删除的文字外，少一个字都必须失败，不能生成成片。

检测产物必须绑定源素材指纹、模型、阈值和策略，并记录全部语音区间、无语音删除区间及预计删除总时长。缺失、陈旧或指纹不一致时禁止渲染；Hermes 应按普通命令失败生成 incident，不得退回旧的字词间隔算法。

无语音检测通过后、正式渲染前，控制器运行 `pipeline.teacher_sticker prepare`。系统必须为每个选题、每条视频分别抽取前、中、后三张代表帧，并只给出至少存在一个合法字幕下方空间的贴片候选矩形，同时给出三个字幕候选带。字幕候选均按“字幕底部距画面底部”的比例定义：`standard=25%`、`raised=30%`、`high=35%`；1080×1920 分别编译为 `marginV=480/576/672`，旧 `13.5% / marginV=260` 低位正式废止。ASS 的 `PlayRes` 必须等于缩放后的交付画布（竖屏 1080×1920、横屏 1920×1080），禁止使用 4K、720p 等源片尺寸；字号、描边、标题坐标和字幕 margin 都以该交付画布为唯一坐标系。抽帧数量不是隔离边界；系统按当前批次、素材、片段范围、三帧哈希及全部候选生成独有证据指纹，外来或过期决策禁止渲染。Agent 先检查原尺寸的所有可用位置，再按 90%、80%、75%、70% 逐档缩小。每档都用本视频三张代表帧确认贴片避脸，并留出至少画面高度 5% 的净空。选首个通过的 `scalePercent` 和 `placementZone`，记录所有排除的较大档。所选字幕档必须列在该候选的 `compatibleSubtitleBands` 中，字幕安全框必须完整位于贴片下方。贴片全片固定；字幕文字按逐句时间轴出现，但空间带全片固定。Python 布局、Node 计划契约和正式渲染入口都会拒绝相交或“字幕在贴片上方”的组合，不自动移动任一对象。字幕是必选层，贴片是可降级层；若当前视频没有同时满足避脸、明显净空和字幕在下方的贴片位，必须关闭贴片但保留字幕。跨老师、账号、机位、场景或选题复用仍被证据链禁止。

贴片在视频缩放后、ASS 标题和字幕之前合成，因此正式标题和字幕始终位于贴片上层。缺少贴片、透明通道、唯一账号或当前 `teacher-sticker-layout.json` 时禁止渲染。

检测通过后，Hermes 入口使用受 `runId` 和 `rendering` 状态双重约束的 `--workflow-full` 通道，直接整批渲染。机器审计仍保留批准计划、高光、无语音检测和标题布局指纹、输出数量及逐条缺失报告。

旧手工 `pipeline.render --job ...` 仍必须先生成样片并登记人工验收。外部执行器不得自行传 `--workflow-full`，只执行控制器返回的命令。

字幕固定单行、最多 13 字、85px；超量按标点、词边界、停顿和逐字时间拆分，禁止换行或缩字号。源素材无语音停顿以 `speech-activity.json` 的 FSMN-VAD 审计为准；人工删除后的最终时间线另做接缝复检。两者均采用严格大于 1 秒、完整删除、保留 0ms 的契约，且不得自动删除任何检测到的人声。缺任何选中项成片，阶段不得推进。

当前 `AUTO_COVER_PIPELINE_ENABLED=true`，自动封面总入口已启用。主流程带有 `coverPipeline={provider: xingzuo-cover, contractVersion: 1, enabled: true}` 的批次到达 `rendered` 后自动进入封面方案与生产，`cover_generated` 后自动执行 writeback。主流程没有有效封面契约的历史批次仍返回 `wait_human: controller` 和 `step=cover_pipeline_paused`，已经 `completed` 的旧批次不会自动补跑。独立制作和单条重测在成片路径回写后按记录决定封面范围，符合条件的记录接入同一套封面流程。

## 7. 自动封面方案、生成与质检

本节是当前启用的 contract v1 能力说明。总开关与批次 manifest 中的 `xingzuo-cover` v1 契约必须同时启用，控制器才会自动进入以下流程。

正式状态机的唯一封面入口是 `pipeline.xingzuo_cover` contract v1。`pipeline.cover`、`pipeline.cover_agent`、`pipeline.cover_selector` 和 `pipeline.cover_compositor` 仅保留为历史模板研究、校准与测试工具，不得用于新批次、不得推进正式 manifest 阶段。

`D:\ai\hermes\.hermes-runtime\skills\creative\xingzuo-cover` 是封面知识、视觉规则和操作流程的唯一维护目录。liveclip 不复制 Skill、参考资料或生产脚本；通过 `XINGZUO_COVER_SKILL_DIR` 定位，未显式设置时从 `HERMES_HOME\skills\creative\xingzuo-cover` 推导。任务契约只声明 Skill、能力和输入输出，不绑定 Hermes、Codex 或模型名。写真 catalog 按批次 IP 选择并把路径和哈希写入任务：陈安逸老师、红莲老师和菲一老师使用完全独立的素材编目，禁止跨库选图；红莲老师的 10 张和菲一老师的 14 张已批准写真分别由各自 `catalog.json` 编目，并仅适配各自固定账号。

控制器在 `rendered` 后依次返回两个 Agent 任务：

- `cover_planning`：执行 AI 完整读取 Skill、版式参考、最终飞书标题、批准正文、核心观点、账号和素材库，为全部选中记录填写主副标题、信息卡及原文证据、版式、场景、隐喻、照片 assetId 和完整生图提示词。
- `cover_production`：以不可变 `cover-production-task.json` 为正式输入。生产脚本只做压缩去 EXIF、FluxPort 请求、task-id 持久化/恢复、下载、JPG/provenance 导出和技术校验；执行 AI 必须实际查看每次成图并记录视觉质检。

十一种版式（含“四角大字”）使用 `%HERMES_HOME%\state\xingzuo-cover\layout-rotation.json` 跨正式批次轮换，以 `batchId + recordId` 幂等占号。月运等不兼容“巨字拆分”的内容跳到下一个合法版式并记录原因。并发由共享锁保护，恢复和重试不重复占号。

每条最多三次付费生成。网络超时只按已经落盘的 task-id 恢复，不计新尝试；第 1、2 次视觉失败只有在记录具体问题并修改完整提示词后才能重试。第 3 次仍有错字、五官、手部、人物比例、文字对比、版式或账号气质等视觉问题时，保存警告并以 `accepted_after_max_attempts` 继续上传。文件损坏、无法解码、比例错误、缺少产物或溯源哈希不一致属于技术失败，始终拒绝上传。

每条产物固定写入 `covers/D<index>/master.png`、`<视频标题>+IMG_NNNN.JPG`、同名 `.provenance.json` 和 `visual-qa.json`。`cover-production-state.json` 逐次记录 prompt 哈希、API task-id、输出路径/哈希、视觉质检、失败原因、修改说明和最终决策。finalizer 校验 selected record、recordId、比例、图片哈希、来源照片和 provenance 后写 `cover-production-complete.json` 并推进到 `cover_generated`。

writeback 只上传完成报告中的 JPG `uploadPath`，写后回读飞书附件 token；生成、finalize 和上传均保持幂等。批次进入 `completed` 后的二次修改属于独立修订：Hermes 可重新加载同一 Skill，按准确 recordId 替换附件并写入 `cover-revisions/<时间>/`，但不得调用主流程 `next`、retry 或 finalize，也不得改变原批次状态。

## 8. 飞书状态与回写

```text
待老师选题
→ 待真人剪辑审字幕
→ 终稿校验中
→ 标题排版中
→ 无语音停顿检测中
→ 视频渲染中
→ 封面方案中
→ 封面生成中
→ 结果回写中
→ 已完成
```

以上是当前启用状态下的正常进度。仅缺少有效 `xingzuo-cover` v1 契约的历史批次显示“视频已完成·封面暂停”。

未选中项为“未选中·不制作”，异常项为“需人工处理”。批次进度字段为“批次/环节/状态/进度/更新时间/说明”。每个动作成功后的 `postSuccessCommand` 会执行 reconcile，恢复运行也必须先 reconcile。同步只触碰机器字段，写后必须回读验证。

最终回写包含成片路径、封面附件、制作进度“已完成”和说明“成片、封面和路径均已回写”。只有全部成功后 stage 才进入 `completed`，控制器才返回 `complete`。

## 9. 停止、继续、去重和恢复

```text
.\liveclip.ps1 status --job <batch-id> --json
.\liveclip.ps1 signal --job <batch-id> --event stop --event-id <消息ID> --json
.\liveclip.ps1 signal --job <batch-id> --event continue --event-id <消息ID> --json
.\liveclip.ps1 reconcile --job <batch-id> --json
```

- 每批一个短期编排锁。新鲜锁不能删除；超过两小时的编排锁可由控制器恢复。渲染另持有 `.render.lock` 执行锁，跨整个编码过程且不按两小时自动删除；暂停/取消无需等待编码，发布前重新校验运行状态。发布与回写期间按素材批次、制作子任务顺序持有编排锁，串行化取消、记录占用和版本切换。
- 群事件按 message-id 去重，保留最近 500 个。
- 停止保留全部产物和断点；继续恢复 `pausedFrom`。
- `next` 根据 manifest 和审计产物推断下一步，不根据聊天记录猜测。

### 按记录集合创建制作任务（首次制作与重渲染统一）

素材批次保存转录、选题和来源；每次实际制作拥有独立任务、批准快照、run-id、计划、输出和回执。一条、多条、分次追加和已完成后重渲染使用同一入口：

```text
.\liveclip.ps1 prepare-render --job <素材批次> --record-id <记录1> --record-id <记录2> --request-id <稳定指令编号> --subtitles-approved --json
```

`--subtitles-approved` 只表示老师明确批准本次指定集合的当前终稿。记录仍须在飞书为“选中”，且每条明确一个当前IP的有效账号。源素材SHA256、原始计划映射和字幕时间轴先校验；正式终稿回读仍使用当前词表与VAD证据。`--dry-run` 不创建任务、不写远端。校验或占用冲突返回 `wait_human / render_task_conflict`，不把正常业务冲突伪装为控制器事故。

每个请求创建 `<素材批次>__render_<请求哈希>`，只复制不可变转录、时间轴、纠错审计和指定计划。原批次 manifest 和其他记录不改写；不要求原批次必须处于等待选题阶段。目标记录已属于原批次未完成生产集合时拒绝重叠，但不阻止其他记录制作。旧批次技术异常或暂停仍须先恢复，不能借新任务绕过来源问题。

同一 request-id 和同一记录集合幂等；相同编号换集合拒绝。已完成请求重投返回完成，新请求编号可创建下一制作版本。新版本不移动或覆盖原批次 `out/` 或旧任务产物，只在成功发布并回读后更新准确记录的成片路径。先做D1/D2，再做D3/D4，再重做D1/D3都是正常请求，无需制造事故。记录集合明确的 `signal subtitles_done --record-id ... --event-id ...` 直接创建上述任务，不受原批次旧业务信号去重影响。

已提交任务的 manifest 是记录占用凭证：完成或明确取消前，其他任务不能制作相同记录；不重叠的任务可以独立推进。普通批次的选题锁定、进度同步和事故同步跳过独立任务占用或已完成的记录，不自动弃选剩余记录。

任务固定读取创建时的飞书轮次键和 record-id，并核验本任务输入文件哈希、素材SHA256以及人工终稿指纹。来源批次其他记录变化、推进后续阶段或切换轮次，不改变该任务的不可变输入与远端记录关联。目标终稿变化仍停止，不能覆盖新稿。新任务只能从素材批次发起；历史轮次的新制作范围需先准确定位其来源记录，不以当前轮的同D序号替代。

```text
.\liveclip.ps1 render-tasks --job <素材批次> --json
.\liveclip.ps1 cancel-render --job <制作子任务> --reason <取消原因> --json
```

取消保留文件和审计，将任务记为 archived 并释放记录占用，不修改飞书人工字段；编码中的旧进程在发布前被最新运行状态拦截。同一任务的并发渲染由独立执行锁拒绝。发布与回写在锁内核对任务状态、终稿前后指纹、准确 record-id 及来源轮次，失败不标记完成。

普通独立任务用准备时每条记录的原成片路径判断是否首次制作。明确要求整组重渲染时使用 `prepare-render --rerender`，单条也可用 `prepare-retest`。成片路径回写后，首次制作自动生成封面；重渲染实时回读飞书「封面」，已有附件则生成新封面并替换，空字段跳过。封面记录集合在进入策划前保存，续跑沿用同一集合。封面写回使用来源轮次和准确 record-id，任务在需要的封面均上传并回读确认后完成。

`prepare-single-render` 兼容单记录调用。`prepare-retest` 同样创建独立任务，现须传 `--request-id <指令编号> --subtitles-approved`，不再归档原批次全部机器产物或将原批次回退。已建立的旧版singleRender任务仍按原绑定校验续跑；可明确取消后创建新版制作任务。

### 使用新转录的单记录重测

如果先建立了一个重新转录并完成两遍纠错的新批次，再复测旧批次的单条飞书记录，使用：

```text
.\liveclip.ps1 prepare-fresh-retest --job <新批次> --source-job <旧批次> --record-id <record-id> --json
```

该入口要求素材 SHA256 一致；旧批次确实没有历史 SHA256 时，只允许其解析后的 `sourcePath` 与新批次为同一个现存本地文件，并把兼容方式写入审计。完整重转录默认要求逐句起止时间完全一致，带绝对源时间范围的定向重转录可按覆盖区间映射。旧时间轴已确认不可信时，可同时传 `--start-utterance <U>` 和 `--end-utterance <U>` 显式锁定新时间轴边界，该决定会写入 `active-retest.json` 审计。入口只锁定指定 record-id，不推送新选题、不克隆飞书记录，也不扩大到同批次其他选中项。准备后必须停在“等待真人剪辑精修字幕”；只有再次收到“字幕精修好了”，才允许回读新终稿。

新批次只承载转录、校验和渲染产物；制作进度与最终成片路径始终回写该记录实际所属的来源批次，不能按新批次号另找或新建飞书行。

已发布成片使用 `out/YYYY-MM-DD/<batch-id>/` 按批次创建日期和批次号两级隔离；日期取自不可变的 batch-id，而不是补跑日期。单条重测使用其下独立 `<retest-id>/`，禁止从其他批次或旧重测目录枚举、覆盖或回填未在本轮计划中的文件。

## 10. 异常与 Codex 交接

Hermes 不修改脚本。外部命令非零退出时：

```text
.\liveclip.ps1 incident --job <batch-id> --step <步骤> --message <摘要> --command <脱敏命令> --exit-code <退出码> --json
```

```text
jobs/<batch-id>/incidents/<incident-id>/
  incident.json
  handoff.md
  logs/
```

诊断包含 batch-id、run-id、失败步骤、脱敏命令、退出码、日志尾部、输入指纹、已有产物、安全重试记录、复现命令和恢复判断。状态进入 `needs_codex`。只有 `retrySafe=true` 才能调用 `workflow retry`；否则把诊断目录交给 Codex。

### 已应用候选的语义事故修订（Codex 专用）

候选已经进入 `topic_candidates` 后，普通 `topic_agent apply` 仍拒绝回退重跑。尚无标题内容、发布行或下游产物，且当前 `needs_codex` 事故的失败步骤为 `topics` 时，Codex 可使用 `topic_agent revise` 修订该阶段的候选。先保存独立修订提案文件，完整复核原文和全部候选，再传入当前事故编号及原 `topic-candidates.json` 的 SHA256：

```text
.venv-sensevoice/Scripts/python.exe -m pipeline.topic_agent revise --job <batch-id> --proposals <独立修订提案.json> --incident-id <当前诊断编号> --expected-candidates-sha256 <原候选文件SHA256> --reason <修订依据> --dry-run
# dry-run 通过并完成语义审阅后，以相同参数去掉 --dry-run 正式应用修订。
```

入口复用普通 apply 的结构、指纹、边界、账号、关键词及重叠校验；不增加猜测性的语义关键词规则，也不把程序退出码 0 当成语义合格。正式修订前将原 manifest、任务、提案、候选、审阅稿及空标题任务归档到 `topic-revisions/<revision-id>/`，重建候选和审阅稿，失效旧的空标题任务。已有填写过的标题提案、最终计划或飞书行时拒绝该入口。写入失败会恢复该组旧文件并保留失败修订审计。

修订始终保持 `stage=topic_candidates` 与 `needs_codex` 事故状态；须核对实际候选、连续原文及审计一致后，再使用 `workflow resolve-incident` 正式恢复。恢复后由执行器重新准备标题任务，不得复用旧任务；标题、高光和飞书发布仍各自按正常流程执行。

## 11. 环境预检

liveclip 自身路径以项目根目录为基准。Windows 人工操作统一从项目根运行 `.\liveclip.ps1`；脚本固定调用 `.venv-sensevoice\Scripts\python.exe`，不依赖 PATH 中的 `python`。运行环境需有项目 Python 依赖、Node.js、FFmpeg/FFprobe、SenseVoice 模型缓存、飞书 Base 配置、FluxPort 图片 API 凭据，以及可读的 `xingzuo-cover` 唯一 Skill 目录和可写的全局版式状态目录。

`requirements.txt` 是核心运行依赖，`requirements-dev.txt` 用于测试，`requirements-cover.txt` 用于独立封面抠图环境。Hermes 不自行安装依赖；预检缺失时交给总控/Codex。

发布项目代码版本前还必须让 `scripts/repository_audit.py --json` 返回成功。该命令只读检查核心代码、测试、文档和已批准封面素材是否都已纳入 Git，并拒绝仍有已跟踪文件改动的工作树；它不会自动暂存或提交文件。该审计用于代码版本发布，不是逐条视频的素材、字幕或时间轴校验；视频制作门闸由批准输入、记录占用、运行状态和成片质量决定。

```text
.\.venv-sensevoice\Scripts\python.exe -m pytest -q
.\liveclip.ps1 preflight --json
node scripts/newcut.mjs doctor
node scripts/validate-public.mjs
.\.venv-sensevoice\Scripts\python.exe -m pipeline.xingzuo_cover --help
.\.venv-sensevoice\Scripts\python.exe scripts/repository_audit.py --json
```

`.env` 只留本机，不能进入仓库或诊断包。日志必须脱敏。

## 12. 主要产物

```text
jobs/<batch-id>/
  manifest.json
  semantic-source.json
  transcript.json
  correction-task.* / correction-proposals.json / correction-report.json
  topic-task.* / topic-proposals.json / topic-candidates.json
  title-task.* / title-proposals.json / semantic-plan.json / feishu-rows.json
  highlight-task.* / highlight-proposals.json / highlight-selection-audit.json
  subtitle-approved-plan.json / subtitle-readback-report.json
  title-layout-task.* / title-layout-proposals.json / title-layout-selection.json
  speech-activity.json
  render-layout-plan.json / render-report.json
  cover-planning-task.* / cover-planning-proposals.json / cover-creative-plan.json
  cover-production-task.* / cover-production-state.json
  cover-production-complete.json / covers/D<index>/ / cover-revisions/ / incidents/ / logs/
```

禁止手工伪造阶段产物绕过闸门。需要修复规则或脚本时，停止批次并交给 Codex。
