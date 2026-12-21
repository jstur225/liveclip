# liveclip

仅对明确登记的 `v3-fast` 批次启用快速选题与 720P 审核草稿试点，执行入口和边界见 `docs/V3_FAST.md`。默认版本和人工确认不变。

完整业务和质量规则以 `docs/LIVECLIP_WORKFLOW.md` 为唯一总说明。Hermes 执行方式见根目录 `HERMES.md`。

新素材默认正式V2，ingest不传版本参数即可；明确使用旧V1时传 `--workflow-version v1`。已有批次按原契约、无版本字段按V1兼容，不自动迁移。V2流程：现有选题及字幕复核后，自动执行现有草稿流程并上传720P审核附件，停止等老师和剪辑看视频、修改“内容”；选题与字幕人工确认后接回原1080P正式后半程。入口、断点和验收见 `docs/FORMAL_V2_TEST.md`；不自动切换旧批次，不将草稿通过视为正式终稿批准。

生产统一入口是 `pipeline.workflow`：素材登记后按顺序完成转录、纠错、选题、标题、飞书推送、高光、人工等待、字幕终稿、标题排版、整批渲染、封面和结果回写。`manifest.json` 是机器状态唯一真源；飞书人工标题、字幕、账号和选题状态是内容唯一真源。

开发模式：仅带 `isolatedTopics` v1 契约的新批次使用独立进程选题与逐条盲审。新登记的 `humanTopicReview=true` 批次中，AI通过项生成标题并以“待选”写入飞书，自动做字幕二次识别与纠错，再等待人工二审选题；人工“选题好了”后冻结选中集合并等待字幕终稿。主会话不得代填独立执行收据，也不运行推送后的旧高光任务。缺少新标记的历史独立批次保留原自动冻结方式。默认关闭，配置和验证见 `docs/ISOLATED_TOPIC_PIPELINE.md`；未知契约禁止回退旧流程。

Hermes 流程在字幕精修后使用受 run-id 约束的直接整批渲染；手工调用旧 `pipeline.render` 仍保留样片验收闸门。`xingzuo-cover` contract v1 已启用，`AUTO_COVER_PIPELINE_ENABLED=true`；带有效 `coverPipeline` v1 契约的批次在视频渲染完成后继续进行封面方案、生成、质检和回写。既有 manifest 和已完成批次不改写。

## 触发方式

- **「跑一轮素材」**：通过 `pipeline.workflow ingest/next` 新建并推进批次，直到等待老师选题
- **「纠错 batch <id>」**：准备本地 Agent 任务包、生成提案、干跑验证、正式应用
- **「选题 batch <id>」**：先运行语义选题 Agent，再运行标题 Agent；两个 Agent 中间不要求用户介入
- **「选题好了 / 字幕精修好了 / 继续」**：使用 `pipeline.workflow signal`，再按 `next` 返回动作继续

## Agent 路由

| agent | 当前状态 | 职责 |
|---|---|---|
| transcriber | 可用 | 抽取音频并用 SenseVoice 转录，输出简体中文和时间轴 |
| corrector | 可用 | 通读任务包并生成纠错提案；由 `correct_agent` 校验和应用 |
| topic-finder | 可用 | 普通新切片正文60～360秒、不设优先时长或数量配额；支持整体、独立分点及相邻分点组合，合理重叠须说明差异；原话证据和历史五维流程均要求候选阶段 hook=null，通过正文审核后再处理标题和高光；完整口播按wholeSource契约，禁止生成标题 |
| title-writer | 可用 | 读取完整DBS默认标题方法，比较受众/方向/原句，联合生成主标题与短标题并保存titlePlan；75公式辅助表达，完成后组装完整飞书行 |
| human-selector | 可用 | 推送完整行、等待人工修改、从飞书读回标题/字幕/状态/账号；不再直接生成旧 selected-plan |
| subtitle-reader | 可用，西安已实跑 | 把飞书人工终稿编译成唯一录制计划；允许删句，严格校验时间轴，不做语义改写 |
| title-layout | 可用，西安D1已实跑 | 飞书终稿后决定1~2行语义分行和唯一标黄词；不输出字号，生成带指纹的布局计划 |
| clipper | 可用，西安已出新样片 | 只读取 layout_ready 计划；消费独立FSMN-VAD无语音审计、逐行libass实测80%、高光安全校验、单行语义字幕和机器审计 |
| cover-designer | `xingzuo-cover` contract v1，当前总入口已启用 | 完整读取外部 Skill，为全部选中记录生成可追溯方案并自动质检；仅处理 manifest 明确启用 `xingzuo-cover` v1 的批次 |

## 本地纠错契约

以下子模块命令均从项目根目录运行，显式使用生产环境 `.venv-sensevoice`，不依赖系统 `python` 是否在 PATH。统一工作流入口仍使用 `.\liveclip.ps1`；该启动器只调用 `pipeline.workflow`，不能用来直接调用其他子模块。

```powershell
.\.venv-sensevoice\Scripts\python.exe -m pipeline.correct_agent prepare --job <batch-id>
# Agent 阅读 correction-task.md 并填写 correction-proposals.json
.\.venv-sensevoice\Scripts\python.exe -m pipeline.correct_agent apply --job <batch-id> --dry-run
.\.venv-sensevoice\Scripts\python.exe -m pipeline.correct_agent apply --job <batch-id>
```

`prepare` 只接受 `transcribed`；正式 `apply` 成功后进入 `corrected`。执行程序不做语义判断，也不调用远程模型，只负责以下边界：

1. 校验批次、转录指纹和逐句原文，拒绝陈旧提案。
2. `prepare` 和 `apply` 都实时读取飞书“纠错词”表；两次词表指纹不同则拒绝陈旧任务。
3. 第一轮任务只向 Agent 展示词表“识别词”作为保护词，不展示“纠正词”；所有识别词必须原样保留，Agent 只负责结合完整上下文理清语义并修正其他确定的 ASR 错字和断句。
4. 第一轮通过后先落盘独立语义中间稿和审计；第二轮再由程序按最长识别词优先、非级联规则严格执行 `识别词 → 纠正词`，禁止 Agent 解释、近义改写或提前替换。
5. 新未知词按原词去重，同时写“识别词”和自动提取的“上下文”（前句 + 原句 + 后句）；“纠正词”留空，永不覆盖已有人工内容。缺少上下文时拒绝创建。
6. 校验简体、置信度、相似度、长度变化和修改理由；任何删除非标点字符的自动纠错提案整批拒绝，口误和复述必须留给人工终稿。
7. 等长修改保留原词时间戳；只允许有证据地补回漏识别文字，并在原句区间重建词时间轴。
8. 应用前保存转录基线，分别落盘第一轮语义稿、第一轮报告、第二轮词表报告和最终总审计。
9. 任一提案或任一轮校验不合法时整批拒绝，不产生部分写入。

## 选题与标题契约

以下是本地文件任务命令；生产批次应驱动 `pipeline.workflow next`，按本批契约完成独立正文审核，不用这组命令跳过审核。普通新切片正文60～360秒（含两端），无优先时长或数量配额；允许介绍整套方法后只讲独立成立的一部分。新登记的普通独立切片按原话证据审核，先确认正文完整、忠实，再核对具体观众、已兑现的收获和可用的原话切口。候选阶段 `hook=null`，通过后写标题并判断实际前五秒。找不到合适高光时保留原开头进入待选。`wholeSource=true` 每个源视频恰好一条、覆盖首句至末句、不拆分、不删句、不加高光，时长按原片；历史审核报告按原版本读取，重新执行五维审核采用当前规则版本4。

```powershell
.\.venv-sensevoice\Scripts\python.exe -m pipeline.topic_agent prepare --job <batch-id>
# Agent 填写 topic-proposals.json
.\.venv-sensevoice\Scripts\python.exe -m pipeline.topic_agent apply --job <batch-id> --dry-run
.\.venv-sensevoice\Scripts\python.exe -m pipeline.topic_agent apply --job <batch-id>

.\.venv-sensevoice\Scripts\python.exe -m pipeline.title_agent prepare --job <batch-id>
# Agent 填写 title-proposals.json
.\.venv-sensevoice\Scripts\python.exe -m pipeline.title_agent apply --job <batch-id> --dry-run
.\.venv-sensevoice\Scripts\python.exe -m pipeline.title_agent apply --job <batch-id>
```

`topic_agent` 只输出内容与边界，正式应用后进入 `topic_candidates`；`title_agent` 在现有调用中执行完整DBS默认方法并代选方向，每条只交一组20字主标题和8字短标题，保存titlePlan的原话、角度及新旧比较；75公式仅辅助表达。视频描述复用最终主标题，完成后才生成 `semantic-plan.json`、`feishu-rows.json` 并进入 `planned`。方法快照与维护说明见 `references/dbs-title-method/README.md`；不新增独立传播复审或人工菜单。

## 字幕回读与录制契约

### subtitle-reader

飞书表格是人工审阅后的唯一真源，必须同时读回：`标题`、`内容`、`状态`、`适用账号`。其中“内容”字段按以下规则编译：

1. 每个非空行必须是 `[HH:MM:SS] 文本`，小时位不得按分钟解析。
2. 时间戳必须非递减，并能唯一匹配当前批次 `semantic-source.json` 中的原始句；原素材同一秒有多句时按原文相似度和顺序消歧，无法唯一确定就拒绝。
3. 人工可以修改某行文字；保留原句音频时间，只替换烧录字幕文字。
4. 人工删掉同一行里的连续文字时，按 SenseVoice 逐字时间剪掉对应音视频；替换文字只改字幕，不剪音频。
5. 人工可以直接删除一行或连续多行；删除即表示对应音视频区间也不录制，不允许渲染器把本地旧字幕补回来。
   直播点名沿用现有转录与纠错结果，不增加自动人名识别规则；人工确认某一整行是在点在线学员姓名或昵称时，直接删除整行，由本规则同步删除该行字幕、音频和画面。
6. 第一行或最后一行被删除时，成片边界随人工稿收缩；中间删行时生成明确的媒体移除区间。
7. 人工新增了无法匹配的时间戳、时间倒序、同秒行数超出原稿或空文本时整条拒绝，不得静默回退本地稿。
8. 编译结果写独立审计文件，记录保留行、改字行、行内删除、整行删除、最终时长和飞书记录指纹；成功后才进入目标 stage=`subtitle_approved`。

### title-layout

1. 只接受 `subtitle_approved`，先运行 `.\.venv-sensevoice\Scripts\python.exe -m pipeline.title_layout prepare --job <batch-id>`。
2. 行数由程序硬判：竖屏标题1~8个有效字符固定单行，9个及以上固定双行，横屏固定单行；任务逐条写入 `requiredLineCount`。Agent 只决定双行时的语义切点、一个2~8字完整标黄词和理由；双行每行至少4个有效字符、字数差不超过3，拼接必须逐字等于飞书标题。
3. 禁止输出字号和坐标。正式 apply 校验通过后生成 `title-layout-selection.json`、`render-layout-plan.json` 并进入 `layout_ready`。
4. 标黄词必须完整落在唯一一行，不得选“为什么/怎么/是否/吗/么/呢”等问句尾巴。

### clipper

1. 只接受 `layout_ready`，只读带字幕终稿与标题布局双重指纹的 `render-layout-plan.json`。
2. 标题、字幕、账号和删句区间全部来自飞书人工终稿；本地 `semantic-plan.json` 只提供原始时间轴证据。
3. 第一轮取最少1条、最多3条样片，合计覆盖字幕改字、行内删句、整行删句；同一条同时覆盖三类时只录这一条。
4. 样片必须检查画面、音频、字幕文字、字幕时序、删句是否真正从音视频移除。
5. 样片通过后才允许整批录制；缺片或校验失败不得把 stage 标成 `rendered`。
6. 自动后期消费独立 `speech-activity.json`：FSMN-VAD 判断人声，波形聚合被不超过100ms短杂音打断的同一停顿并精修边界；连续无人讲话严格超过1秒时，音画整段删除且不保留气口。批准字幕只证明文字对应的真实发声应保留，不能把 ASR `sourceSpans` 整段当成连续人声；无语音候选与字幕时间框冲突时，只保护 VAD 已确认的人声小岛及前后150ms边缘，剩余片段各自仍严格超过1秒就删除。人工删除媒体区间后还要复核拼接接缝和不超过150ms的无语音短残留，但任何桥接不得穿过已确认人声小岛；正文切口做20ms音频淡化。人工删除句首重复词时，在后一次正确表达前的低能量区保留最多150ms自然前摇，淡入必须落在前摇而不是辅音起音上；不得生成画面或恢复被删有声内容。不得自动删除“嗯、啊、就就”等检测到的人声。
7. 高光只能是正文中连续1~3句且最终时长不超过5秒；停顿整理后起点不足5秒则自动取消前置。高光媒体边界严格等于所选句段，不得用前后补边跨入相邻字词。
8. 1080×1920成片字幕固定85px；每个字幕事件只显示一行、最多13字，超量按标点/词边界/停顿拆成下一个逐字时间轴事件，禁止换行或缩字号。短“嗯/啊/哎”等保留音频但并入相邻语义字幕，所有相邻字幕必须零重叠。标题上下行是两个独立事件，每行分别用libass真实试绘到画布80%±1%，字号允许不同。
9. 媒体删除穿过保留字幕时必须把整条人工终稿重新映射到剩余语音；渲染前逐条校验去标点字符序列，除人工明确删除外不得丢字。句首删重复词时用后续低能量区修正字符比例切口，并保留其尾部最多150ms无声前摇；低能量建议切口若进入批准 `sourceSpans`，必须自动钳制并留审计，不再要求老师二次判断。

## 硬性规则

1. 首轮转录只用 SenseVoice，不得接回 faster-whisper。新登记独立选题批次的 `subtitleRecheck` v1 在选题后另用本地 Paraformer 做音频二次识别，独立确认后的明确错字自动修正到 `内容`，`ai字幕疑点` 只保留无法确认项。原始音视频时间轴保留，其他人工修改受保护。完整契约见 `docs/AI_SUBTITLE_RECHECK_PLAN.md`。
2. 转录和纠错结果统一为简体中文。
3. 不复用旧选题、旧人工审核或历史字幕修改结果来冒充本轮纠错。
4. 纠错提案必须由本地 Agent 结合前后文判断；不得用固定替换表冒充 Agent。
5. `manifest.json` 是唯一阶段状态源。
6. 凭据只进入 `.env`，不得输出到日志或文档。
7. 只有 `planned` 才允许推飞书；只有 `layout_ready` 且覆盖三类修改的样片经用户验收后才允许整批录制。
8. 纠错词的唯一真源是飞书“纠错词”表；`correction-lexicon.json` 只是本批次审计快照。
9. 飞书人工修改后的标题、字幕、状态和账号是后续唯一真源；禁止本地旧值覆盖人工值。
10. 人工从飞书删除行内文字或整行字幕，等同于删除对应逐字/整句音视频区间，不是只隐藏字幕。
11. 字幕回读解析失败必须整条报错，禁止静默使用本地字幕兜底。
12. 正式整批录制前必须先通过1~3条样片，并覆盖改字、行内删句、整行删句三类验收。
13. 人工只负责错别字和明确不要的语义内容；自动录制层不得清理检测到的有声口吃或口头禅，只删除FSMN-VAD确认的超过1秒无语音区间。
14. 画面标题等于飞书标题去除 `D1｜`/`第一条｜` 等管理序号；文件名可以保留序号。
15. 标题分行与标黄必须在 `title-layout` 固化；渲染器只执行逐行80%测量。布局或测量审计失败不得渲染。
16. 高光只能复制人工批准的完整句段，禁止为“自然切点”跨句补入前一个末字或后一个语气词；自然度只用音视频淡入淡出处理。
17. 相邻字幕必须满足 `当前结束时间 <= 下一条开始时间`；`layoutAudit.subtitles.overlapEvents` 必须为0，否则样片作废且不得登记验收。

以下第 18～29 条是旧 CP-01/BG-01/SH-01 手工模板链路的历史兼容规则，不适用于带 `coverPipeline.provider=xingzuo-cover` 的新自动批次，也不得被新控制器路由。新自动批次只以外部 `xingzuo-cover/SKILL.md`、版式参考和 contract v1 任务为封面规则来源。

18. CP-01 以首轮认可稿作为视觉母版；人物需要参与一次身份锁定的整体融合重绘。每次重绘必须同时读取授权原视频帧，禁止拿上一代生成封面继续生成，避免脸部累计变形。
19. CP-01/BG-01 的原像素硬抠图默认只用于结构校准和遮罩；SH-01 例外：其紫色贴纸轮廓本来就是设计语言，正式路径必须使用授权原帧的原像素人物本地合成，禁止 API 重绘人物。
20. 封面中文必须逐字正确并保持视觉母版的粗重展示字体；禁止程序透明挖孔。做旧只能是细微纸张/油墨颗粒，不能出现大洞、方洞或虚线缺口。
21. 抠图模型固定为 `models/cover-matting/models/birefnet-portrait/birefnet-portrait.onnx`，字体固定为 `assets/fonts/NotoSansSC-VF.ttf`；缺失时失败，禁止静默下载到用户缓存。
22. 封面文字越界、出现边框、人物来源无法追溯到原帧、脸手变形或缺少生成审计时不得进入 `cover_generated`。
23. 当前封面 API 实际输出约1K即可交付：接受精确3:4的 `1086×1448`，归档时等比缩放到 `1080×1440`。西安D1实测 `$0.019/张`；异步轮询异常必须先按 task-id 找回结果，禁止盲目重提并重复扣费。
24. 封面中的原始演示屏、PPT、墙面标签、数字和场景文字属于环境证据，允许保留；“无额外文字”只禁止模型凭空增加第二套标题、宣传语、Logo或水印。
25. 三套封面标题契约分别是：CP-01=`leading+rear+connector+frontLines`，BG-01=`topicGlyphs+hookLines+supportingLine`，SH-01=`heroLabel(额外四字主题)+subtitleLines(完整飞书标题)`。CP/BG 的分层拼接及 SH 的 `subtitleLines` 必须逐字等于飞书标题去管理前缀后的正文；SH 的 `heroLabel` 允许由 Agent 基于正文证据提炼，不要求连续出现在原标题中。
26. BG-01 四宫格主题必须正好4字；SH-01 顶部主题也必须正好4字，占顶部约88%~94%宽度，固定使用项目字体 `assets/fonts/ZCOOLKuaiLe-Regular.ttf`、字形 bbox 内完整深紫到浅紫渐变和粗白描边，禁止回退普通 Noto 黑体；人物整圈加约5px紫色轮廓，下方完整标题1~2行，另加2~4个始终可见的无文字绿色小素材。SH-01 每一行副标题必须独立测量并达到约86%~94%画布宽，短行允许使用显著更大字号，不得共用上一行字号。
27. SH-01 背景默认保留授权原帧的电视/演示屏和现场空间，只能降饱和、降对比和冷灰蓝统一，禁止清空成纯色背景；原像素人物必须按源坐标叠回场景。绿色装饰必须放在标题区之外的可见负空间，不能生成后再被人物或底部大字完全覆盖。
28. BG-01 API v2 已于2026-08-26完成一次测试：四宫格与标题通过，但模型借用了参考人物的近景脸和竖指手势，属于身份硬失败，`productionEligible=false`。禁止继续整体人物重绘；下一轮只允许 API 生成无人黑金环境与后层四字，再由本地合成器叠原像素人物和前景钩子。SH-01 已通过人工验收，批准母版固定为 `references/template-1/sh-01-approved-v1.png`。
29. 风格参考图中的创作者标记、平台水印和伪文字都属于污染，不是模板元素；模型复制、仿造或生成替代标记时直接硬失败。真实视频场景文字允许保留不代表参考图水印也允许保留。

## 主要模块

| 模块 | 用途 | 状态 |
|---|---|---|
| `pipeline.workflow` | Hermes 统一状态机、锁、去重、断点、同步和诊断交接 | 生产统一入口 |
| `pipeline.transcribe` | SenseVoice 转录 | 可用 |
| `pipeline.correct_agent` | 本地纠错 Agent 任务、校验、应用和审计 | 可用 |
| `pipeline.correction_lexicon` | 飞书纠错词表三字段读取、带上下文补词和指纹校验 | 可用 |
| `pipeline.topic_agent` | 按内容产出的语义选题任务、完整性与合理重叠规则、候选审计 | 可用 |
| `pipeline.title_agent` | 完整DBS标题方法、主短标题联合生成、titlePlan与证据校验、完整飞书行组装 | 可用 |
| `pipeline.topics_local` | 旧启发式兼容与通用飞书行函数 | 非默认入口 |
| `pipeline.sanitize_local` | 词义替换原型 | 未纳入当前流程 |
| `pipeline.feishu_sync` | 飞书推送；完整回读人工标题/内容/状态/账号（含清空值） | 可用 |
| `pipeline.subtitle_reader` | 飞书人工字幕严格解析、同秒消歧、删句编译与审计 | 可用，待西安实跑 |
| `pipeline.title_layout` | 标题语义分行、精确标黄、指纹与 layout_ready 闸门 | 可用，西安D1已实跑 |
| `pipeline.speech_activity` | 独立FSMN-VAD无语音区间、素材指纹与删除审计；不渲染 | 可用 |
| `pipeline.render` | 只消费布局批准计划；手工命令保留样片闸门，workflow 用 run-id 直接整批 | 可用 |
| `pipeline.xingzuo_cover` | provider-neutral 封面方案契约、全局版式轮换、不可变生产任务、JPG/provenance/视觉QA终检 | 新自动批次生产入口 |
| `pipeline.cover_selector` | 旧 CP-01/SH-01 选择和低置信度确认 | 仅历史手工兼容，不由新批次路由 |
| `pipeline.cover_compositor` | 旧模板本地合成 | 仅历史手工兼容 |
| `pipeline.cover_agent` | 旧三模板生产辅助 | 仅历史手工兼容 |

## 环境

- Python：项目 `.venv-sensevoice` 或兼容的 Python 环境
- ASR：`iic/SenseVoiceSmall`
- VAD：`iic/speech_fsmn_vad_zh-cn-16k-common-pytorch`
- ffmpeg：项目 `ffmpeg/bin/`
- 自动封面总开关：`AUTO_COVER_PIPELINE_ENABLED=true`（当前启用）
- 封面 Skill：`XINGZUO_COVER_SKILL_DIR`；默认由 `HERMES_HOME/skills/creative/xingzuo-cover` 推导，Skill、参考和脚本只维护一份
- 封面全局状态：`XINGZUO_COVER_STATE_DIR`；默认由 `HERMES_HOME/state/xingzuo-cover` 推导
- 封面 Python：项目 `.venv-cover`（换机器可重建）
- 封面抠图模型：项目 `models/cover-matting/`（必须随项目复制，不需重新下载）
- 封面字体：项目 `assets/fonts/NotoSansSC-VF.ttf`
