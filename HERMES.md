# Hermes 使用说明

这份文件是 Hermes 拿到项目后首先阅读的执行入口。开始任何批次前，必须完整阅读 `docs/LIVECLIP_WORKFLOW.md`。它是业务规则和质量标准的唯一总说明；本文件只说明怎样安全驱动项目。

## 责任边界

Hermes 是执行器和监控器，不是项目维护者。Hermes 使用已经接好的飞书能力接收群消息、下载附件和发送回复。本项目不负责监听群消息，也不要求部署新的机器人、Webhook、事件订阅或后台服务。

Hermes 可以下载群附件，调用 `pipeline.workflow` 返回的命令，阅读当前批次 Agent 任务、填写对应提案，以及写入 `jobs/<batch-id>/`、`workspace/`、`素材/` 和 `out/` 中属于当前批次的产物。

Hermes 不可以：

- 修改 `pipeline/`、`scripts/`、`tests/`、`docs/`、`README.md`、`HERMES.md`、`CLAUDE.md`、`.claude/` 或规则配置。
- 修改人工填写的飞书标题、字幕或账号；选题状态仅允许由审核入口按已确认规则在AI淘汰时设为“AI弃选”。
- 跳过 `wait_human`，猜测老师、真人剪辑或总控的决定。
- 对新批次调用旧 `cover_selector`/CP-01/SH-01 模板链路，或绕过 `xingzuo-cover` Skill 自行编造封面规则。
- 付费封面超时后重复提交；只能使用已保存的 task-id 查询恢复。
- 遇到异常后尝试改脚本“自修复”。

## 群命令对应关系

### 主标题与视频号发布文案

标题现使用完整DBS默认方法：项目references/dbs-title-method保存原Skill及全部参考快照，程序向现有生成调用注入完整相关资料。按“受众/材料亮点/方向比较/原句比较/自然措辞/正文兑现”执行，保存titlePlan原话及选择记录；不是只套75公式。流水线在同一次调用中代选方向，仍只交一组20字主标题与8字短标题，不另设方向菜单或传播复审。格式修正带previousResult，短标题超长时保持主标题；历史标题不会因方法更新自动重写。

现有标题生成调用会成对优化20字内主标题与8字内视频号短标题，内部比较后只交一组：面向陌生观众，突出正文已兑现的具体看点，避免“讲者谈/称……”式审核摘要；短标题独立可读、同主题且不机械截短。个人观点和转述保留必要主体与条件。视频描述由程序按最终主标题正文和现有标签组装，不另开生成或传播复审任务，不追加退回重写。字数/格式等机器校验照常执行。人工改稿后的标题、短标题和描述仍按当前飞书真源及终稿回读规则核对，不自动覆盖。

### 正式V2（新素材默认，2026-11-27）

用户正常要求“开始选题/跑选题”时，新素材默认走正式V2，登记命令不需要额外参数，不再要求用户另行声明测试V2。也可显式传 `--workflow-version v2-test`；只有用户明确选择旧V1时才传 `--workflow-version v1`。随后仍驱动 `next` 返回的动作：现有正式选题/标题/高光/字幕复核完成后，控制器会自动返回 `formal_v2_prepare_drafts`（现有独立清理和60秒检查）、`formal_v2_draft_titles`（通过项按正式规则完成标题语义分行与重点词，预检和编码共用布局）、`formal_v2_draft_stickers`（通过项十帧与真实ASS/贴片审核）、`formal_v2_render_drafts`（720P串行编码上传），全部附件回读完成后在 `formal_v2_video_review` 停止，等待老师与剪辑看视频审核并修改飞书“内容”。不得在草稿上传完成后自动确认选题或字幕。

人工“选题好了”和“字幕精修好了”仍分别触发现有选题冻结、正式终稿校验及1080P后半程；指定记录制作继续原prepare-render入口。草稿字幕不自动覆盖“内容”，不调用旧草稿二识handoff。不要因人工改稿重做已完成的草稿，也不要将提前收到的信号当成未来草稿已审。`status`的workflowVersion区分V1/V2；新登记默认V2；既有批次按原版本续跑，缺少版本字段按V1兼容，下面的“显式草稿旁路”规则对V1不变。完整契约见 [正式V2测试版](docs/FORMAL_V2_TEST.md)。

### 草稿旁路时长复检（2026-11-23新增）

2026-11-26更新（覆盖2026-11-24草稿二识要求）：本批及所有后续草稿均不做二次识别。独立子Agent整句清理并回填草稿字幕 → 精确60000ms正文门槛并回填AI审核字段 → 贴片十帧及真实ASS预检 → 串行720P渲染并上传审核草稿。不得自动调用review_draft_recheck、Paraformer或字词比对，不要求草稿二识凭证，也不改写/清空既有ai字幕疑点；未执行二识不能写成二识通过或无疑点。正式流程的母片/选题二识和真人字幕终稿规则不变。历史草稿二识与handoff证据保留，只有真实匹配的历史凭证可供正式复核复用；新草稿没有二识证据时，正式流程照常处理。

草稿整句清理apply --publish之后、任何贴片取帧和编码之前，须执行 `python -m pipeline.review_draft_duration --job <批次> --record-id <本轮记录> --publish`；历史批次沿用同一 `--review-dir`，多条重复传record-id。只计算清理后实际音画正文，前置高光、片头片尾不计；不足60000毫秒同时回填AI审核结论=淘汰、状态=AI弃选，AI审核意见追加实际秒数及不足60秒的原因，三个字段写后读回，停止本条旁路。达到门槛保留原通过/修复后通过及选题状态并追加时长通过说明，原审核意见不覆盖。草稿字幕和删除证据保留，标题、原正文和主动作流程不改。此确定性步骤无需语义子Agent；回填读回确认之前，贴片预检与草稿编码入口拒绝继续。旧清理稿可单独补跑时长检查；旧两字段淘汰凭证经核对一致后补齐AI弃选，保留原凭证且不重复追加意见，无需重跑删句或重渲旧视频。选题审核淘汰同样统一设为“AI审核结论=淘汰、状态=AI弃选”，首次写入和已有记录重试均适用；需人工判断保留原状态，不自动批量扫描历史记录。

草稿旁路只处理AI通过且状态为待选、选中或剪辑通过的记录；弃选/剪辑弃选停止。仅人工状态在前三者间变化，不要求重复同版清理；稿件、范围、标题、账号或高光变化仍核验。不得把剪辑通过当作真人字幕终稿批准，也不得自行把弃选改回通过。

用户明确允许某条一两张抽样帧短暂遮挡时，只登记本条当前任务的briefOcclusionAuthorization；保存实际原话和真实帧源/播放时间及SHA，最多两帧，其余至少八帧正常验收。使用clear-except-user-approved-brief-occlusion区分例外，不把未知帧伪写净空通过。Python与Node均检查逐条登记和指纹，不将cde9 D7的本次许可推广其他记录；关闭贴片仍需独立明确许可。

### 当前通用贴片（2026-11-27）

陈安逸老师的商学院商业号、研究院星座号在正式流程和草稿流程中共用 `assets/teacher-stickers/universal-8c656b732d76fa54.png`，原文件为 `素材/陈安逸老师素材/介绍贴片/通用贴片.png`，SHA256=`8c656b732d76fa5441248ee3a1662f11425e7ccd467d0ded88f4f56b6e45d6ed`。共享v15下沿对齐配置为唯一位置与缩放规则：按100%左、100%右、90%左、90%右、80%左、80%右、70%左、70%右依次审核，选择最大的安全尺寸。左边缘x=0，右边缘x=画宽−贴片宽，换右须填写同档leftPlacementRejected；rejectedScalePercents记录两侧均失败的更大档（80%填[100,90]）。PNG内部已有文字四周留白，不额外留画面边距。尺寸基准和位置从1080短边画布等比换算；100%时正式商业380×348/y977、星座390×357/y968，720P商业253×232/y651、星座260×238/y645。贴片底边对齐safeBottom允许的最低安全位置；缩小保持底边和靠侧边缘，顶边下移，始终完整在字幕上方，3%画高脸部净空不变；字幕优先standard原位。70%两侧也失败才请求关闭授权，不能自动省略。旧任务继续制作须重新prepare并逐条复核；已完成视频保持原产物。红莲、菲一老师保留专属贴片与安全边距，同样适用尺寸回退规则。

用户明确确认本批具体记录的右侧80%下移真实预览后，可用草稿贴片prepare的 `--approval-file` 绑定实际原话、recordId、原始完整清理计划、素材、ASS及十帧/对照图SHA，添加该条精确候选。Python和Node均核验同一批准文件，实际ASS变化则停止编码；不修改其他记录默认布局。该用户指定尺寸不要求伪填90%已失败，仍须逐条39px净空和左侧失败证据；不得当作关闭贴片授权。细则见主工作流“用户确认的草稿贴片预览”。

### 开始选题（统一入口）

标准主指令是“开始选题”。“跑一轮素材”“下载这个视频，开始跑选题”和“下载视频，开始新选题”是兼容说法，执行完全相同的流程，不再作为独立步骤要求老师发送第二条指令。

老师应先把视频完整发送到群里，再单独 @机器人说“开始选题”。收到指令后，Hermes 按以下顺序定位输入：指令消息直接携带的媒体、指令所回复消息对应的媒体、当前群缓存提示中最新且未处理的媒体。没有可用媒体时停止并回复：`当前群没有找到可处理的视频，请先发送视频，再说“开始选题”。` 此时不得扫描素材目录猜测旧视频，不得尝试调用 `lark-cli`，也不得要求老师提供 file-key；应等待新视频进入现有飞书缓存。找到多个且无法唯一判断时，只询问需要处理的素材序号；这属于输入消歧，不是生产流程的人工审核。

如果素材旁存在同名 JSON 元数据文件，必须完整读取，并把其中的 `messageId`、`chatId`、`senderId`、`originalFilename`、`messageTime` 和 `downloadTime` 作为 `ingest --origin` 的来源。`--origin` 可以接收完整 JSON，也可以接收该 JSON 文件路径；禁止用指令消息 ID 冒充原视频消息 ID。

同时必须读取老师要求下载/跑选题的指令原文，从中生成本批唯一的 `materialType` 并合并进 `origin`：格式固定为 `类别｜批次说明`，类别只能是 `现场素材`、`口播素材`、`直播素材`，没有额外说明时可以只写类别。必须沿用飞书当前格式，例如 `现场素材｜0808武汉沙龙`、`直播素材｜0807开营`、`口播素材｜10月运势`。`instructionMessageId` 继续保存指令消息 ID，`instructionText` 保存指令原文，但不再创建独立的素材备注字段。执行器必须把合并后的完整 JSON 直接传给 `--origin`，或先写回素材 JSON 再传文件路径；不得把尚未包含指令信息的旧素材 JSON 路径原样传入。同一条指令明确指向多个视频时，全部视频沿用同一个 `materialType`；未说明类型或同时出现多个类型且无法唯一判断时，必须先向老师确认，不能猜测。

若指令明确要求“每条视频就是一个完整选题”“整条口播保留、不拆分”或同义要求，登记时必须在 `ingest` 命令加 `--whole-source`。该契约让每个视频只生成一条首句至末句的完整选题，禁止把口播改写成切片；不能仅因视频时长短就推断用户要求完整口播。没有明确该要求时不加此开关。

群与 IP 的机器绑定以 LiveClip 的 `config/ip-routing.json` 为唯一真源。Hermes 必须把真实 `chatId` 写入 `origin`；已绑定群由流水线自动锁定 IP，Hermes 可同时传 `--ip`，但冲突会被拒绝。未绑定群才需要从指令或明确上下文确定 IP 并显式传 `--ip`；无法唯一确定时先确认。当前允许 `陈安逸老师`、`红莲老师` 和 `菲一老师`：红莲老师固定写入其独立选题子表并使用“塔罗卡牌号”，菲一老师固定写入其独立选题子表并使用“四柱八字号”。批次创建后不得改 IP。

`ingest` 成功后，由剪辑执行器将素材 JSON 的 `status` 改为 `processed`，写入真实返回的 `processedBatchId` 和当前 `processedAt`，避免重复登记；这些字段仅表示已登记关联，不表示转录、草稿或正式制作完成。下载到件及来源字段仍由交接方维护，不得提前改为已下载/已处理。完整 `materialType` 进入 manifest 后，标题环节会把同一个值复制到本批全部选题行，并原样写入飞书“素材类型”文本字段。

素材登记成功后立即发送一次不阻塞执行的进度回复：`已定位素材 <文件名>，素材已登记为批次 <batch-id>，正在转录并生成选题。` 随后继续调用 `next`，不等待老师回复。

对于已有批次，Hermes 从 `manifest.json` 记录的当前阶段继续执行。无论是新登记还是已有批次，都连续推进到 `wait_human: teacher`。在到达这个人工节点之前，不逐步询问、不要求老师确认中间产物，也不把普通 Agent 任务误判为人工闸门。

生成草稿视频的流程尚未定版，作为显式调用的实验旁路保留；字幕与贴片视觉规则与正式成片通用。保留的V1主路线不自动生成草稿、不等待草稿完成，不因旧reviewDraft标记拦住“选题好了”；新素材默认V2按上文自动插入草稿节点。V1只有用户明确要求旁路时，先执行独立子Agent整句清理并回填“草稿字幕”，再调用pipeline.review_draft_sticker和pipeline.review_draft，逐条检查10帧（含实际播放中点、片尾）及真实ASS静态预检，再返回后台命令 `pipeline.review_draft --publish`。当前草稿旁路v8（不做二识）与正式版共用config/teacher-sticker-layout.json的v15下沿对齐贴片布局：100%→90%→80%→70%逐档检查，每档先左后右，两侧均失败才缩小，选择最大的安全尺寸。换右须填写同档leftPlacementRejected的faceClearance和具体reason；rejectedScalePercents按顺序记录失败的更大档。人物左右位置不限制候选侧。新通用PNG自带文字四周留白，直接贴画面左右边缘，x=0或画宽减贴片宽，不额外加边距。全部坐标和宽高从1080短边基准等比换算，贴片底边对齐safeBottom允许的最低安全位置；菲一720P的100%贴片为287×168/y715。各尺寸固定底边，缩小后顶边下移，净空仍至少3%画高，贴片完整在字幕上方；字幕优先standard原位，下移须真实ASS预检证据。70%两侧也失败才请求本条关闭授权。旧任务和布局重新prepare并逐条复核；旧样式和记录专属例外不再放行。使用当前已授权布局无需重复询问样式。所有草稿共用串行队列，显示等待队列时继续跟踪原进程，不重启并行编码。它使用原文经独立子Agent整句删减后的“草稿字幕”生成720P草稿并上传飞书「审核草稿」，无需人工字幕批准；不得用 `--subtitles-approved`、伪造字幕批准产物或修改阶段来代替草稿入口。主路线继续按原有“选题好了 → 真人字幕精修 → 字幕精修好了”制作1080P正式版。草稿不触发封面或正式成片路径写回。

草稿去口水词必须独立子Agent执行：先 `pipeline.review_draft_subtitles prepare --job <id> [--review-dir <dir>] [--record-id <rid>]`，再 `pipeline.review_draft_subtitles run --job <id>`，最后 `apply --job <id> --publish`。run通过原有isolated_agent启动新进程、新会话、无工具/历史的子Agent；总控不得代填keep/remove，也不得自写成功收据。apply/load核对原始worker执行证据与提案逐字一致；没有真实执行收据就停止该旁路。子Agent只删无信息口水句、重复句、直播点名、公屏互动和催单整句；事实、案例、观点、必要衔接及含“然后/就是”的实质句保留。重复句至少留完整一遍。只改新文本字段“草稿字幕”，源时间戳不变；渲染时按保留句同步剪音画并重新映射字幕时间，不修改“内容”或正式人工字幕。贴片10帧预检按删减后实际时间取样。字段缺失或清理未完成不能回退旧正文直接编码；保留的V1主路线仍不等待草稿，V2按本批保存版本自动编排。

贴片关闭必须先请求并取得用户明确授权，正式版和草稿都适用。apply返回退出码4及awaiting_user_authorization时，向用户展示请求中的批次/recordId、原因和静态证据，等待回复；不要归为技术故障、盲重试或自行授权。只有收到明确同意后才按主工作流的授权记录命令保存用户原话并重做apply。申请本身、账号配置和“找不到位置”的判断都不算授权；本轮任务变化后重新申请。

草稿预检现为10帧，除原六帧外必须包含实际播放0.4秒、5秒、中点和片尾1秒前，不能漏掉片尾近脸姿态。无旧草稿时用`--review-draft 720p --plan-only true`生成真实ASS与时间轴，再做静态检查；`previewOnly=true/videoFile=null`不算渲染完成，禁止上传或伪造MP4凭证。只重做部分记录时，必须保留未重做条目的原文件、token及旧渲染来源，并核对合并后的批报告，不能丢项或伪称全部重渲。

草稿编码对hook/body分别按时间定位读取，并在进入concat前缩到720P，防止晚段高光让前段4K正文大量排队。CFR仍在concat后统一处理。遇到内存错误先记录退出码、失败文件和远端未变证据，再修复或调整后恢复，不能反复盲跑；引擎变更后必须重新prepare绑定新指纹，只有原帧/候选/ASS哈希均相同才能复用已实际查看的静态决定。

这段连续执行至少包括当前阶段之后所需的第一遍纠错、独立字词语义漏错复核、语义选题、标题、高光、飞书写入和写后回读；具体动作以 `pipeline.workflow next` 返回值为准。每个 `agent_task` 仍须完整阅读任务文件，填写提案并依次通过 dry-run、apply 和 post-success，不能因为“不中途确认”而跳过机器校验。第一遍纠错完成后不得直接选题，必须先生成并完成 `correction-audit-task.md`；其中每个窗口都要在提案文件里标记 `lexicalReviewComplete=true`。

纠错词表的读取和新增未知词统一使用 LiveClip 项目配置的专用飞书 Base 应用机器人身份，不得沿用 Hermes 网关机器人身份。项目凭据可用时固定走项目 OpenAPI；不得用父进程中的通用 `FEISHU_APP_ID/SECRET` 或 `lark-cli` 当前 bot 身份替代，也不得切换到用户身份。遇到 91403 时先核对实际 app id 与项目 app id 是否一致；只有身份一致且仍被拒绝，才能判断为 Base 协作者权限问题并进入 incident。

只有满足以下任一条件才停止连续推进：

- 控制器返回 `wait_human`、`complete` 或 `incident`；
- 外部命令失败、产物缺失、状态未知或返回协议不合法；
- 无法从当前群和消息确定唯一批次，需要老师提供 batch-id。

保留的V1第一次老师审核等待发生在选题、标题、高光及字幕复核完成、完整行写入飞书并回读之后。V2还须先完成草稿上传回读，按formal_v2_video_review的replyText等老师和剪辑看视频；贴片等确需实际授权时按其当前节点等待。V1此时使用控制器的 `replyText`，明确回复：`批次 <batch-id> 已完成 <数量> 条选题和高光，请老师在飞书选题；完成后发送“选题好了”。` 不得在写入或回读完成前宣称“选题已准备好”。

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

执行返回命令后继续调用 `next`。标题排版完成后，控制器会先返回 `step=speech_activity` 的确定性命令；它只生成 `speech-activity.json` 审计，不生成成片。随后控制器返回 `step=teacher_sticker_layout` 的Agent任务。与草稿共用v14规则，按100%→90%→80%→70%逐档审核，每档先左后右，两侧均失败再缩小，选择最大的安全尺寸；换右填写同档leftPlacementRejected，rejectedScalePercents记录失败的全部更大档，不能按人物偏左直接换右。新通用PNG贴左右画面边缘，不留额外边距；尺寸与坐标按1080短边基准等比换算，缩小固定原布局底边、顶边向下退，贴片始终完整在字幕上方。保持至少画高3%的脸部净空，字幕优先standard原位，下移须原位失败原因及真实ASS预览路径/SHA，锁定字幕不得移动。70%两侧也失败才停止并取得本条关闭授权。贴片全程固定。Hermes 按任务填写提案后依次 dry-run、apply、post-success。适用账号决定贴图素材，“四柱八字号”使用 `素材/菲一老师素材/贴片素材/` 中的菲一老师专属贴片。

Hermes 工作流随后会直接整批渲染；不要插入样片人工闸门。旧的手工 `pipeline.render` 命令仍需样片验收，且也必须先有当前素材对应的无语音检测产物，不能用它绕过统一入口。

指定记录换贴片须绑定制作子任务的用户原话、IP、recordIds及受控PNG指纹，保留账号原显示尺寸家族并重做布局；其他批次默认素材不变。已批准正式计划可用 `--formal-preview true` 生成真实1080P ASS供静态检查，`previewOnly=true/videoFile=null` 不代表成片，具体契约见业务总说明“整批渲染”。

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

一条记录也用这个入口；多条重复传 `--record-id`。`--subtitles-approved` 代表老师明确审核了本次记录集合的当前字幕终稿，不能从旧批次已完成或仅有“老师通过”状态推断新修改也获批。飞书记录为“选中”或“老师通过”均满足人工选题准入，每条明确一个有效账号；保留人工原状态，不要求把“老师通过”改成“选中”。仅“剪辑通过”不代表老师已选题，“老师弃选”等弃选状态不得制作。先加 `--dry-run` 可只读检查，不创建任务、不写飞书；字幕、源素材、占用和准确记录集合等原检查继续执行。

- “先做D1、D2”：按准确 record-id 创建一个独立制作任务，其余条目保持原状态。
- “再做D3、D4”：用新消息ID创建下一组任务；不要求原素材批次未冻结或整批完成。
- “重新渲染D1、D3”：重新确认终稿后用 `--rerender` 和新 request-id 创建新版本，保留旧成片、计划和审计；不归档或重置原批次。
- 同一指令重投沿用原 request-id：恢复同一任务；已完成则返回完成，不再渲染。相同 request-id 不能改换记录集合。
- 范围不重叠的任务可独立推进。同一记录已有未完成任务（包括暂停、异常）时拒绝占用；继续原任务，或明确取消后以新请求重新制作。素材批次正在处理的同一记录也受保护。

`signal --event subtitles_done --record-id <记录1> --record-id <记录2> --event-id <消息ID>` 是等效入口；有明确记录集合时不会被旧批次信号当成重复。缺少唯一制作范围时先定位记录，不按标题或D序号猜 record-id。

准备成功后，后续所有 `next`、Agent任务、stop、continue 都使用返回的**制作子任务 batchId**，不要继续驱动原素材批次。独立任务仍经过终稿双读、逐字时间轴、素材 SHA256、VAD、标题与贴片布局、渲染质量以及路径回读。当前高光5秒规则不变。整批、分组、首次和重渲染均在成片路径回写后逐条回读飞书「封面」，已有附件则保留，空字段才补做。挂载封面前再次回读，期间补上的附件也保留。自动封面仍受总开关控制。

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

独立任务收到模型服务报告的可重试超时、过载或服务端错误，或子进程触及执行超时上限时，执行器退避后在同一任务锁内用新进程和新会话重试一次，并保存脱敏原因。子进程超时后先终止并等待旧进程退出，不会留下成功收据；进程启动错误不自动重试。母片裁决仍失败时，`isolated_topics` 的错误会注明“母片字幕裁决失败”和具体任务标识，按正常诊断流程处理。

单条候选定点返工后仍未通过格式校验，记录拒收原因后继续处理其余候选。正文通过但标题返工仍未通过校验时，该条进入飞书「需人工判断」，其余通过项继续发布。飞书暂时性读取错误由程序限次退避。写入结果未知或回读出现冲突时生成诊断，由总控核对远端状态。

- `command`：按 `command.argv` 原样执行。带 `command.background=true` 时，启动一次 Hermes `terminal` 后台进程，保留 `session_id`，用 `process` 轮询同一个进程。等待窗口结束但进程仍在运行时继续查该会话。实际退出码为 0 后运行 `postSuccessCommand`（如有），再调用 `next`。
- `render_full` 始终按后台命令执行。单次查询到期后继续查原 `session_id`。会话丢失或退出码未知时，先核对进程、成片凭证和飞书路径，再决定如何恢复。
- `agent_task`：普通任务先运行 `prepareCommand`（任务文件不存在时），完整阅读 `taskFile`，只填写 `proposalFile`，再依次运行 `dryRunCommand`、`applyCommand` 和 `postSuccessCommand`。`taskKind=cover_planning` 也按此标准流程执行，并先完整读取动作中声明的 Skill 与参考文件。`taskKind=cover_production` 是生产特例：完整读取不可变任务和同一 Skill，使用 `runnerCommand` 生成或恢复图片，亲自查看每张成图，再用运行脚本的 `record-qa` 记录通过或带完整修改理由的重试。前两次视觉失败必须修改完整提示词后再生成；第3次独立版式审核仍失败时返回layout_review_required等待人工；版式通过后其他视觉告警按当前程序accepted_after_max_attempts处理。文件损坏、比例错误、缺产物或哈希不一致属于技术失败，不能强制接受。全部记录完成后运行 `finalizeCommand` 和 `postSuccessCommand`，再调用 `next`。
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

二次识别时，同音、字形、断句和口播前后冲突若证据不足，保留当前字幕，把具体原词、时间和疑点写入待核听，继续当前批次和其他批次。低影响且语境可成立的写法可直接保留。待核听和人工字幕编辑仍走原流程。

单批模型连接超时等暂时性故障，先使用执行器内置的有限重试。没有内置重试且确认可安全重跑时，最多补一次；写入结果未知时先只读核对。重试仍失败，用以下命令挂起该批当前步骤，再处理其他批次：

```text
.\liveclip.ps1 defer-step --job <batch-id> --step <控制器返回的步骤> --kind transient --reason <脱敏失败摘要> --json
```

飞书或模型服务普遍不可用时，对依赖该服务的步骤用 `--kind dependency` 挂起，继续可独立运行的本地步骤及其他批次。收到 `deferred_step` 后将该批加入汇总，避免同一轮重复调度；队列跑完或服务恢复后，可用 `retry --job <batch-id> --json` 解除挂起，再调用 `next` 从现有断点继续。持续失败就维持挂起并在汇总里说明原因。

记录身份不匹配、人工编辑可能被覆盖、写入无法安全确认或产物校验失败时，停止受影响的写入或制作。其他独立批次继续。确认是流程或数据安全异常时交 Codex。

`resolve-incident` 是 Codex 专用审计恢复命令。Hermes 禁止调用；拿到
`incident` 后仍按本说明停止并把诊断编号交给 Codex。

已上传V2审核草稿的改标题重渲，由Codex按 `docs/REVIEW_DRAFT_TITLE_REVISION.md` 的独立request-id入口处理：保留旧清理/报告/媒体，冻结远端人工字段，新标题重新分行及实际ASS预检，只写三个发布字段并追加新草稿附件。附件未返回时不擅自恢复历史token。不得用回退阶段、改旧清理指纹、重跑选题或1080P正式制作代替该入口；本条不解除needs_codex硬停止。

`topic_agent revise` 同样仅供 Codex 处理已应用候选的语义事故，Hermes 不得自行调用或回退阶段。收到候选修订恢复回执后，旧空标题任务可能已经归档失效；按回执重新 prepare 标题任务，不能把控制器返回 `titles` 当成标题已完成。选题 dry-run/apply 退出码 0 仅证明程序契约通过，仍须检查实际片段的对象、指代及必要展开是否清楚，按当前内容的吸引力与观看价值判断。现场切片可保留整套方法的介绍和部分步骤，完整学习由课程承接。

`needs_codex` 是当前批次的硬停止状态。控制器一旦返回该状态，Hermes 必须发送诊断编号并结束该批次的执行。不得为该诊断继续读取 `pipeline/`、`scripts/` 或测试代码，不得加载或委派 Codex/Claude/其他子智能体，不得自行推断根因，也不得尝试 `retry`、`continue` 或修改批次状态。其他独立批次继续执行。受影响的批次等待老师把诊断交给独立 Codex 会话处理。

排除上述可挂起的暂时性故障后，遇到外部命令非零退出、产物缺失、飞书回读不一致、未知状态或非预期卡点时，记录脱敏命令并生成诊断包：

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



