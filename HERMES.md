# Hermes 使用说明

这份文件是 Hermes 拿到项目后首先阅读的执行入口。开始任何批次前，必须完整阅读 `docs/LIVECLIP_WORKFLOW.md`。它是业务规则和质量标准的唯一总说明；本文件只说明怎样安全驱动项目。

## 责任边界

Hermes 是执行器和监控器，不是项目维护者。Hermes 使用已经接好的飞书能力接收群消息、下载附件和发送回复。本项目不负责监听群消息，也不要求部署新的机器人、Webhook、事件订阅或后台服务。

Hermes 可以下载群附件，调用 `pipeline.workflow` 返回的命令，阅读当前批次 Agent 任务、填写对应提案，以及写入 `jobs/<batch-id>/`、`workspace/`、`素材/` 和 `out/` 中属于当前批次的产物。

Hermes 不可以：

- 修改 `pipeline/`、`scripts/`、`tests/`、`docs/`、`README.md`、`HERMES.md`、`CLAUDE.md`、`.claude/` 或规则配置。
- 修改人工填写的飞书标题、字幕、账号或选题状态。
- 跳过 `wait_human`，猜测老师、真人剪辑或总控的决定。
- 对新批次调用旧 `cover_selector`/CP-01/SH-01 模板链路，或绕过 `xingzuo-cover` Skill 自行编造封面规则。
- 付费封面超时后重复提交；只能使用已保存的 task-id 查询恢复。
- 遇到异常后尝试改脚本“自修复”。

## 群命令对应关系

### 开始选题（统一入口）

标准主指令是“开始选题”。“跑一轮素材”“下载这个视频，开始跑选题”和“下载视频，开始新选题”是兼容说法，执行完全相同的流程，不再作为独立步骤要求老师发送第二条指令。

老师应先把视频完整发送到群里，再单独 @机器人说“开始选题”。收到指令后，Hermes 按以下顺序定位输入：指令消息直接携带的媒体、指令所回复消息对应的媒体、当前群缓存提示中最新且未处理的媒体。没有可用媒体时停止并回复：`当前群没有找到可处理的视频，请先发送视频，再说“开始选题”。` 此时不得扫描素材目录猜测旧视频，不得尝试调用 `lark-cli`，也不得要求老师提供 file-key；应等待新视频进入现有飞书缓存。找到多个且无法唯一判断时，只询问需要处理的素材序号；这属于输入消歧，不是生产流程的人工审核。

如果素材旁存在同名 JSON 元数据文件，必须完整读取，并把其中的 `messageId`、`chatId`、`senderId`、`originalFilename`、`messageTime` 和 `downloadTime` 作为 `ingest --origin` 的来源。`--origin` 可以接收完整 JSON，也可以接收该 JSON 文件路径；禁止用指令消息 ID 冒充原视频消息 ID。

同时必须读取老师要求下载/跑选题的指令原文，从中生成本批唯一的 `materialType` 并合并进 `origin`：格式固定为 `类别｜批次说明`，类别只能是 `现场素材`、`口播素材`、`直播素材`，没有额外说明时可以只写类别。必须沿用飞书当前格式，例如 `现场素材｜0808武汉沙龙`、`直播素材｜0807开营`、`口播素材｜10月运势`。`instructionMessageId` 继续保存指令消息 ID，`instructionText` 保存指令原文，但不再创建独立的素材备注字段。执行器必须把合并后的完整 JSON 直接传给 `--origin`，或先写回素材 JSON 再传文件路径；不得把尚未包含指令信息的旧素材 JSON 路径原样传入。同一条指令明确指向多个视频时，全部视频沿用同一个 `materialType`；未说明类型或同时出现多个类型且无法唯一判断时，必须先向老师确认，不能猜测。

群与 IP 的机器绑定以 LiveClip 的 `config/ip-routing.json` 为唯一真源。Hermes 必须把真实 `chatId` 写入 `origin`；已绑定群由流水线自动锁定 IP，Hermes 可同时传 `--ip`，但冲突会被拒绝。未绑定群才需要从指令或明确上下文确定 IP 并显式传 `--ip`；无法唯一确定时先确认。当前允许 `陈安逸老师`、`红莲老师` 和 `菲一老师`：红莲老师固定写入其独立选题子表并使用“塔罗卡牌号”，菲一老师固定写入其独立选题子表并使用“四柱八字号”。批次创建后不得改 IP。

`ingest` 成功后，将素材 JSON 的 `status` 改为 `processed`，写入返回的 `processedBatchId` 和当前 `processedAt`，避免同一素材重复登记。完整 `materialType` 进入 manifest 后，标题环节会把同一个值复制到本批全部选题行，并原样写入飞书“素材类型”文本字段。

素材登记成功后立即发送一次不阻塞执行的进度回复：`已定位素材 <文件名>，素材已登记为批次 <batch-id>，正在转录并生成选题。` 随后继续调用 `next`，不等待老师回复。

对于已有批次，Hermes 从 `manifest.json` 记录的当前阶段继续执行。无论是新登记还是已有批次，都连续推进到 `wait_human: teacher`。在到达这个人工节点之前，不逐步询问、不要求老师确认中间产物，也不把普通 Agent 任务误判为人工闸门。

这段连续执行至少包括当前阶段之后所需的第一遍纠错、独立字词语义漏错复核、语义选题、标题、高光、飞书写入和写后回读；具体动作以 `pipeline.workflow next` 返回值为准。每个 `agent_task` 仍须完整阅读任务文件，填写提案并依次通过 dry-run、apply 和 post-success，不能因为“不中途确认”而跳过机器校验。第一遍纠错完成后不得直接选题，必须先生成并完成 `correction-audit-task.md`；其中每个窗口都要在提案文件里标记 `lexicalReviewComplete=true`。

纠错词表的读取和新增未知词统一使用 LiveClip 项目配置的专用飞书 Base 应用机器人身份，不得沿用 Hermes 网关机器人身份。项目凭据可用时固定走项目 OpenAPI；不得用父进程中的通用 `FEISHU_APP_ID/SECRET` 或 `lark-cli` 当前 bot 身份替代，也不得切换到用户身份。遇到 91403 时先核对实际 app id 与项目 app id 是否一致；只有身份一致且仍被拒绝，才能判断为 Base 协作者权限问题并进入 incident。

只有满足以下任一条件才停止连续推进：

- 控制器返回 `wait_human`、`complete` 或 `incident`；
- 外部命令失败、产物缺失、状态未知或返回协议不合法；
- 无法从当前群和消息确定唯一批次，需要老师提供 batch-id。

正常情况下，第一次人工等待必须发生在选题、标题和高光均已完成，完整行已经写入飞书并通过回读之后。此时使用控制器的 `replyText`，明确回复：`批次 <batch-id> 已完成 <数量> 条选题和高光，请老师在飞书选题；完成后发送“选题好了”。` 不得在写入或回读完成前宣称“选题已准备好”。

首次交接或换机器后，先做只读预检：

```text
.\liveclip.ps1 preflight --json
```

必需项未通过时不要开始批次，也不要自行安装或改项目，将缺失项交给总控/Codex。

### 素材登记与连续推进

1. 用现有飞书连接取得指令明确指向或缓存提示中的视频附件。
2. 保留视频消息元数据，并把指令消息 ID、指令原文和完整的 `类别｜批次说明` 素材类型一并写入 `origin`。
3. 登记批次：

```text
.\liveclip.ps1 ingest --source <本地路径> [--ip <陈安逸老师|红莲老师|菲一老师>] --origin <JSON消息元数据> --json
```

4. 保存返回的 `batchId` 和原群映射。
5. 标记素材元数据为已处理，并发送登记进度回复；该回复不暂停流程。
6. 执行返回动作。成功后执行 `postSuccessCommand`（若存在），再循环调用：

```text
.\liveclip.ps1 next --job <batch-id> --json
```

### 同一批次重新选题（正常能力）

老师要求“重新选题”“再跑一次选题”时，对明确的现有 batch-id 调用：

```text
.\liveclip.ps1 reselect --job <batch-id> --request-id <本次指令的稳定编号> --reason <老师重选原话或准确摘要> --json
```

这是 Hermes 可执行的普通入口，不要求 Codex、不制造 incident，也不要求再次确认同一授权。`request-id` 优先使用该重选消息 ID；不来自消息时使用稳定操作编号，网络/进程中断后必须沿用同一编号重试。相同编号不会再开一轮，不同指令可继续开新轮。`--dry-run` 可只读预览，`rounds --job <batch-id> --json` 可查看当前轮及历史归档。

入口保留原转录及两遍纠错，归档旧轮候选、标题、计划、高光、本地飞书关联和远端审阅快照，清理当前轮旧机器产物并返回新轮 `next` 动作。下一步应是 `agent_task / topics`，执行器必须重新 prepare 并完整重审素材，不能照搬旧候选，也不能把历史条数当配额。新任务、提案和计划的 `topicRoundKey` 必须保留；跨轮旧提案即使源字幕指纹相同也会被拒绝。选题时长和审核规则按该批次流程执行，保留语义完整性和合理重叠规则。

飞书旧行无需先删除。它们保持原样，新轮通过不同的“批次”记录键（如 `<batch-id>__r0002`）隔离，D序号可在各轮重新从1开始；群命令仍使用原逻辑 batch-id。查询、人工信号、高光和回写只处理当前轮，不覆盖或批量删除旧轮的标题、字幕、选题状态。旧轮快照是切换时的记录，远端旧行以后的人工修改仍留在原记录。

已冻结集合、字幕批准/制作产物、远端已有制作进度、当前事故/暂停等真实冲突会返回 `reselect_conflict`，不自动改为 `needs_codex`；按具体事实处理，不能改 manifest 绕过。读取失败或准备期间人工内容变化时，原轮保持，可沿用 request-id 重试。切换中断时 `next` 会先返回 `reselect_recovery`；执行它后再继续，不能绕过恢复去应用旧产物。正常重选与 Codex 专用的候选事故 `topic_agent revise` 是两个入口。

### 选题好了（冻结当前轮）

```text
.\liveclip.ps1 signal --job <batch-id> --event selection_done --event-id <群消息ID> --json
```

这是未指定记录集合的兼容入口：锁定当前尚未由独立任务承接的选中项，然后等待真人剪辑。其余待选、弃选和已独立制作的记录保持原状，不自动弃选。老师明确说“先做这几条”“再做另一组”或“重新渲染”时，使用下方独立制作入口，不重复发送整批信号。

### 字幕精修好了

```text
.\liveclip.ps1 signal --job <batch-id> --event subtitles_done --event-id <群消息ID> --json
```

控制器同时按“消息 ID”和“业务信号”去重。即使飞书把同一句“选题好了”或
“字幕精修好了”以新的消息 ID 再次投递，也只会返回当前断点，不会重复冻结、
重复渲染或生成诊断包。Hermes 应直接采用返回的 `action`，不要自行推断或补发
前一个信号。以上是未指定记录集合的兼容行为；指定 record-id 的新制作请求按 request-id 去重，不受原批次曾接收过业务信号的限制。

执行返回命令后继续调用 `next`。标题排版完成后，控制器会先返回 `step=speech_activity` 的确定性命令；它只生成 `speech-activity.json` 审计，不生成成片。随后控制器返回 `step=teacher_sticker_layout` 的 Agent 任务，按本条视频的三张代表帧检查贴片位置和尺寸。人物偏左时只检查右侧，偏右时只检查左侧，居中时检查两侧。从原尺寸开始，再按 90%、80%、75%、70% 逐档检查，每档检查任务列出的可用位置。选最先通过的尺寸和位置，填写 `scalePercent`、`placementZone`、人脸净空和兼容字幕带，用 `rejectedScalePercents` 记录所有已排除的较大档。只有全部候选失败才关闭贴片，记录所有已检查的尺寸和原因，并保留独立核对过的字幕带。贴片全程固定。Hermes 按任务填写提案后依次 dry-run、apply、post-success。适用账号决定贴图素材，“四柱八字号”使用 `素材/菲一老师素材/贴片素材/` 中的菲一老师专属贴片。

Hermes 工作流随后会直接整批渲染；不要插入样片人工闸门。旧的手工 `pipeline.render` 命令仍需样片验收，且也必须先有当前素材对应的无语音检测产物，不能用它绕过统一入口。

当前 `AUTO_COVER_PIPELINE_ENABLED=true`，自动封面总入口已启用。manifest 带有
`coverPipeline={provider: xingzuo-cover, contractVersion: 1, enabled: true}` 的批次到达
`rendered` 后继续进入 `cover_planning` 和 `cover_production`，完成技术终检后执行飞书
writeback。没有有效封面契约或批次级 `enabled` 不为 `true` 的历史批次仍返回
`cover_pipeline_paused`，不得为其补写契约或自动补跑；已经 `completed` 的旧批次不受影响。

### 状态、停止、继续、重试

```text
.\liveclip.ps1 status --job <batch-id> --json
.\liveclip.ps1 signal --job <batch-id> --event stop --event-id <群消息ID> --json
.\liveclip.ps1 signal --job <batch-id> --event continue --event-id <群消息ID> --json
.\liveclip.ps1 retry --job <batch-id> --json
```

`重试` 只对诊断包明确标记为安全重试的当前步骤生效，其他异常必须交给 Codex。

### 分组制作与重新渲染（统一入口）

老师明确给出制作范围并确认这些记录的字幕已审核后，使用素材批次 batch-id、准确的飞书 record-id 和本次指令稳定编号：

```text
.\liveclip.ps1 prepare-render --job <素材批次> --record-id <记录1> --record-id <记录2> --request-id <本次消息ID> --subtitles-approved --json
```

一条记录也用这个入口；多条重复传 `--record-id`。`--subtitles-approved` 代表老师明确审核了本次记录集合，不能从旧批次已完成推断新修改也获批。飞书记录仍须为“选中”，每条明确一个有效账号。先加 `--dry-run` 可只读检查，不创建任务、不写飞书。

- “先做D1、D2”：按准确 record-id 创建一个独立制作任务，其余条目保持原状态。
- “再做D3、D4”：用新消息ID创建下一组任务；不要求原素材批次未冻结或整批完成。
- “重新渲染D1、D3”：重新确认终稿后用 `--rerender` 和新 request-id 创建新版本，保留旧成片、计划和审计；不归档或重置原批次。
- 同一指令重投沿用原 request-id：恢复同一任务；已完成则返回完成，不再渲染。相同 request-id 不能改换记录集合。
- 范围不重叠的任务可独立推进。同一记录已有未完成任务（包括暂停、异常）时拒绝占用；继续原任务，或明确取消后以新请求重新制作。素材批次正在处理的同一记录也受保护。

`signal --event subtitles_done --record-id <记录1> --record-id <记录2> --event-id <消息ID>` 是等效入口；有明确记录集合时不会被旧批次信号当成重复。缺少唯一制作范围时先定位记录，不按标题或D序号猜 record-id。

准备成功后，后续所有 `next`、Agent任务、stop、continue 都使用返回的**制作子任务 batchId**，不要继续驱动原素材批次。独立任务仍经过终稿双读、逐字时间轴、素材 SHA256、VAD、标题与贴片布局、渲染质量以及路径回读。当前高光5秒规则不变。首次制作自动进入封面流程。重渲染在成片路径回写后逐条回读飞书「封面」，有附件的生成新封面并替换，空字段跳过。混合制作请求按每条记录原有的成片路径区分首次制作和重渲染。自动封面仍受总开关控制。

```text
.\liveclip.ps1 render-tasks --job <素材批次> --json
.\liveclip.ps1 cancel-render --job <制作子任务> --reason <取消原因> --json
```

取消只归档该任务的机器状态并保留历史产物，不改变飞书人工字段或将记录弃选；旧渲染进程即使完成编码，也不能再发布回写。终稿改动时取消旧任务，重新确认审核后创建新请求，不能改指纹绕过。

`prepare-single-render` 保留为单记录兼容入口。`prepare-retest` 也改用独立任务，必须提供 `--request-id <本次指令编号> --subtitles-approved`，不再移动原批次整个 `out/`。已有旧版 singleRender 任务按原契约继续，也可明确取消后从素材批次创建新版任务。

## 五类动作怎么执行

### 命令解释器

动作中的 `argv` 应直接作为子进程参数数组执行。`argv[0]` 是项目生产 Python 时，直接启动该可执行文件，不要改写成系统 `python`、`bash` 或把整串交给 shell。`liveclip.ps1` 只由 PowerShell 执行，禁止 `bash liveclip.ps1`、`sh liveclip.ps1` 或在 Bash 中直接运行该脚本。PowerShell 7 可用 `pwsh -NoProfile -File <项目绝对路径>/liveclip.ps1 ...`；如果脚本执行策略禁止加载，改用项目 `.venv-sensevoice/Scripts/python.exe -m pipeline.workflow ...`，不修改系统执行策略。子模块仍按动作给出的生产 Python argv 调用。

### 独立选题与字幕精查

manifest 带 `isolatedTopics={version:1,enabled:true}` 的批次使用 `pipeline.isolated_topics run` 和 `pipeline.topic_review run` 两个普通 `command` 动作。必须原样执行返回命令；命令内部创建独立无工具会话，不得由群主会话代填结果或自行编写审计收据。审核自动触发。新登记且带 `bodyFirstReview=true` 的批次逐条独立审核正文。通过后检查标题和原话开头，随后用控制器返回的 `title_agent apply` 命令应用审核报告内的标题。

新登记的 `humanTopicReview=true` 批次将AI通过项以“待选”推送，随后自动精查字幕，等待人工二审选题。新批次的全片二识和母片裁决在选题之前完成；选题后按需定点重识别。人工在表格中改成“选中／弃选”，发送原有“选题好了”后才冻结制作集合，再进入真人字幕终稿节点；不得自动把AI通过项改为选中。识别尚未结束时收到的选题完成信号会保存，识别及回写完成后自动继续，无需重复提醒。不要运行会改变已审核开头的旧高光任务。没有通过项时停止并给出报告；缺少新标记的历史独立批次仍沿用原自动冻结方式。正式运行环境为新登记批次启用，已有批次按各自契约运行。配置、上下文预算和验证见 `docs/ISOLATED_TOPIC_PIPELINE.md`。

- `command`：按 `command.argv` 原样执行。带 `command.background=true` 时，启动一次 Hermes `terminal` 后台进程，保留 `session_id`，用 `process` 轮询同一个进程。等待窗口结束但进程仍在运行时继续查该会话。实际退出码为 0 后运行 `postSuccessCommand`（如有），再调用 `next`。
- `render_full` 始终按后台命令执行。单次查询到期后继续查原 `session_id`。会话丢失或退出码未知时，先核对进程、成片凭证和飞书路径，再决定如何恢复。
- `agent_task`：普通任务先运行 `prepareCommand`（任务文件不存在时），完整阅读 `taskFile`，只填写 `proposalFile`，再依次运行 `dryRunCommand`、`applyCommand` 和 `postSuccessCommand`。`taskKind=cover_planning` 也按此标准流程执行，并先完整读取动作中声明的 Skill 与参考文件。`taskKind=cover_production` 是生产特例：完整读取不可变任务和同一 Skill，使用 `runnerCommand` 生成或恢复图片，亲自查看每张成图，再用运行脚本的 `record-qa` 记录通过或带完整修改理由的重试。前两次视觉失败必须修改完整提示词后再生成；第 3 次仍只有视觉问题时记录警告并接受。文件损坏、比例错误、缺产物或哈希不一致属于技术失败，不能强制接受。全部记录完成后运行 `finalizeCommand` 和 `postSuccessCommand`，再调用 `next`。
- `wait_human`：如有 `syncCommand` 先执行一次，再停止循环，按 `waitingFor` 等待老师、真人剪辑或总控的新群命令。
- `complete`：发送 `replyText`，关闭本批次主动执行，但保留全部产物。
- `incident`：发送 `replyText`，停止本批次，不修改脚本，把 `incidentPath` 交给 Codex。

动作 JSON 的 `schemaVersion` 当前为 `1`。未知版本、未知动作或缺少必需字段都按异常处理，不能猜。

`agent_task` 是任务文件交接，不是创建新会话的命令。旧流程不验证生成者与复核者是否使用不同会话，80句阅读窗口也不代表独立子 Agent；不得仅凭“独立复核”的角色名称宣称上下文已隔离。独立选题流程通过专用 `command` 和会话收据验证；其余现状与范围见 `docs/AGENT_CONTEXT_DESIGN.md`。

`step=speech_activity` 仍属于普通 `command`：它使用 FSMN-VAD 判断人声、用波形聚合短杂音打断的同一停顿并精修边界，只把得到双重证据且聚合后连续超过1秒的无语音区间加入删除计划，并明确打印“未执行渲染”。正式渲染不能用批准字幕的整个 ASR 时间框豁免静音，只保护 VAD 已确认的人声小岛及前后150ms；动作停顿剩余片段严格超过1秒仍删除，并校验 `noSpeechReconciliation` 时长守恒。人工删字边界、拼接接缝、短残留画面和字幕字符完整性继续独立复检；句首删重复词时会在后一次正确表达前保留最多150ms低能量自然前摇，但不会恢复人工删除的有声内容。Hermes 只负责执行和转发失败；不得编辑检测产物、接缝审计、阈值或素材指纹。

新自动封面流程没有低置信度人工确认点。十种版式由共享状态按
`batchId + recordId` 全局轮换，崩溃恢复和视觉重试不会重复占号。任务中的最终飞书标题、
批准正文、账号、素材、照片 assetId 和原文证据必须保持可追溯；不得用旧模板选择结果替代。
批次完成后的二次修改不调用 workflow 的 `next`、`retry` 或 `finalize`，由 Hermes 在主状态机外
重新加载同一 Skill，按准确 recordId 替换飞书附件，并把审计写入
`cover-revisions/<时间>/`；原 manifest 保持 `completed`。

## Agent 任务文件

| 环节 | 任务文件 | 提案文件 |
| --- | --- | --- |
| 纠错 | `correction-task.md` | `correction-proposals.json` |
| 字词漏错复核 | `correction-audit-task.md` | `correction-audit-proposals.json` |
| 选题 | `topic-task.md` | `topic-proposals.json` |
| 标题 | `title-task.md` | `title-proposals.json` |
| 高光 | `highlight-task.md` | `highlight-proposals.json` |
| 标题排版 | `title-layout-task.md` | `title-layout-proposals.json` |
| 老师介绍贴片位置和尺寸 | `teacher-sticker-scale-task.md` | `teacher-sticker-proposals.json` |
| 封面方案 | `cover-planning-task.md` | `cover-planning-proposals.json` |
| 封面生产与视觉质检 | `cover-production-task.md` | `cover-production-state.json` |

所有任务与提案都在 `jobs/<batch-id>/`。必须先 dry-run，再 apply。校验失败时不要自行放宽门槛。

两遍纠错的 `applyCommand.background=true` 表示正式应用须用 Hermes `terminal` 后台运行。记录返回的 `session_id`，用 `process` 的 `poll` 或 `wait` 跟踪同一个进程。一次等待结束时若进程仍在运行，继续查原会话。实际退出码为 0 才执行 `postSuccessCommand`。如果控制器返回 `applyCommand.resume=true`，先确认原进程已退出，沿用现有任务和原提案，重新 dry-run 后继续 apply。实际命令失败按异常流程处理。

两遍纠错都沿用现有飞书词表。按任务模板填写 `unknownTerms`。长句、人名、数字和一次性疑点留在批次报告。可复用的 2–6 字词单独提交 `term`、`suggestion`、`utteranceIndex` 和 `kind`。同一词对在两份独立素材中出现后才送飞书人工确认。普通待确认记录不保护原词，也不会使其他新版任务过期。生效规则变化时重新 prepare，复查提案并重新 dry-run。继续按批次串行执行会写同一词表的正式应用，旧断点按原提案恢复。

## 重复消息和断点

- 所有群信号都传 `--event-id`。重复消息不会重复推进。
- 每批同一时间只能有一个执行者；遇到运行锁时等待当前进程，不删除新鲜锁文件。
- `manifest.json` 决定下一步，不根据群里的旧回复猜阶段。
- 机器退出或重启后先运行 `reconcile`，再运行 `next`：

```text
.\liveclip.ps1 reconcile --job <batch-id> --json
.\liveclip.ps1 next --job <batch-id> --json
```

## 异常交给 Codex

`resolve-incident` 是 Codex 专用审计恢复命令。Hermes 禁止调用；拿到
`incident` 后仍按本说明停止并把诊断编号交给 Codex。

`topic_agent revise` 同样仅供 Codex 处理已应用候选的语义事故，Hermes 不得自行调用或回退阶段。收到候选修订恢复回执后，旧空标题任务可能已经归档失效；按回执重新 prepare 标题任务，不能把控制器返回 `titles` 当成标题已完成。选题 dry-run/apply 退出码 0 仅证明程序契约通过，仍须检查实际片段是否履行开头承诺、对象和指代是否清楚。

`needs_codex` 是硬停止状态。控制器一旦返回该状态，Hermes 必须发送诊断编号并立即结束当前执行，不得继续读取 `pipeline/`、`scripts/` 或测试代码，不得加载或委派 Codex/Claude/其他子智能体，不得自行推断根因，也不得尝试 `retry`、`continue` 或修改批次状态。即使 Codex CLI、API Key 或委派失败，也仍然保持停止，等待老师把诊断交给独立 Codex 会话处理。

外部命令非零退出、产物缺失、飞书回读不一致、未知状态或非预期卡点时，记录脱敏命令并生成诊断包：

```text
.\liveclip.ps1 incident --job <batch-id> --step <步骤> --message <错误摘要> --command <脱敏命令> --exit-code <退出码> --json
```

诊断包位于：

```text
jobs/<batch-id>/incidents/<incident-id>/
  incident.json
  handoff.md
  logs/
```

标准群回复使用返回的 `replyText`：

> 批次 `<batch-id>` 卡在 `<step>`，流程已停止且未修改脚本。诊断编号 `<incident-id>`，请交给 Codex 处理。

## 标准群回复

- 未找到素材：`当前群没有找到可处理的视频，请先发送视频，再说“开始选题”。`
- 登记并开始：`已定位素材 <文件名>，素材已登记为批次 <batch-id>，正在转录并生成选题。`
- 待选题：`批次 <batch-id> 已完成 <数量> 条选题和高光，请老师在飞书选题；完成后发送“选题好了”。`
- 待字幕：`批次 <batch-id> 已冻结 <数量> 条选题；请真人剪辑精修字幕，完成后发送“字幕精修好了”。`
- 完成：使用控制器返回的 `replyText`。独立制作任务按实际更新封面的条数回复。

优先使用控制器返回的 `replyText`，避免文案与真实状态不一致。
