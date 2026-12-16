# LiveClip 执行架构与维护关系

执行本技能前完整阅读本文件，再读项目`docs/LIVECLIP_WORKFLOW.md`和`HERMES.md`。`SKILL.md`提供操作入口，本文件负责职责、素材交接和维护关系。

## 职责与身份

```text
飞书群消息 → feishu-bot-setup接收/历史查询/支持的下载与到件核对
           → 本地媒体 + JSON sidecar
           → liveclip-workflow驱动LiveClip控制器
           → 选题/草稿/人工审核/正式制作/业务表回写
```

| 用户的问题 | 负责方 |
| --- | --- |
| 消息接收、权限、历史、下载、检查今天素材 | feishu-bot-setup |
| 就绪媒体的登记、选题、纠错、草稿或制作 | liveclip-workflow / pipeline.workflow |
| 选题与字幕、草稿附件、成片路径等业务表操作 | 项目当前配置的pipeline.feishu_sync及业务入口 |
| 技术故障、控制器事故 | Hermes先诊断、局部修复并验证；无法解决或需业务决定时交总控/Codex |

网关机器人身份负责群消息和媒体交接；LiveClip业务应用身份负责选题表及制作数据。两套凭据、权限和token不混用。剪辑Skill不复制下载恢复、网关配置、机器人部署或历史API实现。

到件技能缺失时说明具体缺项并暂停输入交接，不假定工具可用，不自行实现绕过下载。一次流水线请求不授权自动重启gateway、建立定时巡检或心跳。

## 本地素材交接

标准交接需媒体和sidecar：文件存在、非空且下载完成；localPath指向该文件，实际大小匹配sizeBytes，保留来源messageId、chatId、originalFilename和时间信息。非标准来源须有用户明确允许处理的事实。不把仍在增长或不完整的文件报成已到件。

新origin还须合并实际制作指令的instructionMessageId、instructionText及materialType=类别｜批次说明；类别为现场素材、口播素材或直播素材。来源媒体消息ID与制作指令ID不同，不互相伪装；不写凭据或授权头。

同一对话已准确核实的媒体可继续使用，不因本轮没有缓存提示要求重传；仍核对路径、sidecar和来源群。输入歧义先消歧，只查询到件不启动制作。已有processedBatchId时核对原批次，不重复登记。到件方维护下载完成与来源字段；交接成功且ingest返回真实batchId后，由剪辑执行器按HERMES写sidecar的status=processed、processedBatchId和processedAt，确认本次登记关联。这不表示已完成转录、草稿或正式制作，也不能提前写或冒充下载完成。

## 执行边界

入口为`D:\ai\liveclip\liveclip.ps1`，固定使用项目生产Python。到件交接仍走已有下载能力。Hermes拥有内部代码读取、局部技术修复和补齐项目已声明依赖的权限，保留原样备份与验证记录，按[self-repair.md](references/self-repair.md)恢复，不擅改业务规则或扩展服务部署。ingest和next返回待执行动作；按准确argv、任务和post-success驱动，不手工重建状态机。

新素材默认正式V2，常规登记不需要额外版本参数：原选题完成后产720P草稿上传，停等老师与剪辑看视频、改“内容”，人工通过后接回原1080P制作。用户明确选择旧V1时传`--workflow-version v1`；显式`--workflow-version v2-test`仍有效。版本保存到新批次，已有批次不迁移，缺少版本字段的历史批次按V1。详见项目`docs/FORMAL_V2_TEST.md`。

## 唯一正文与加载入口

主提示词唯一正文为`D:\ai\liveclip\_skill_liveclip-workflow.md`。架构说明与专题参考的唯一正文在`D:\ai\liveclip\references\hermes-liveclip-workflow\`。Hermes安装目录的SKILL.md、README.md和references/*.md均只保留加载指令，要求完整读取对应项目文件，不维护第二份正文。主提示词中的相对README和references按本目录解析。

项目根`SKILL.md`仅是概览；`docs/LIVECLIP_WORKFLOW.md`是业务总规范，`HERMES.md`是执行协议。主提示词正文修改后，下次实际读取即生效，不需要复制到Hermes；发现信息的frontmatter、文件位置或参考清单变化时才需更新加载入口。不要把正文重新粘贴进安装入口。

保留原脚本文件名作为兼容入口，在项目根执行：

```powershell
.\.venv-sensevoice\Scripts\python.exe scripts/sync_liveclip_workflow_skill.py --check --destination D:\ai\hermes\.hermes-runtime\skills\creative\liveclip-workflow
.\.venv-sensevoice\Scripts\python.exe scripts/sync_liveclip_workflow_skill.py --apply --destination D:\ai\hermes\.hermes-runtime\skills\creative\liveclip-workflow
```

check只读核对加载指令和来源路径；apply先备份被替换文件，再安装Markdown加载入口，不复制正文、不删除额外文件、不反向覆盖维护源。非Markdown兼容脚本仍按源安装。额外文件会保留并返回非零，需核查后处理。来源项目必须可读，路径不可读先检查挂载，不能回退过期全文副本。

此轮将Hermes定位调整为有自主排障和局部技术修复权限的使用者，并同步SOUL的通用工作原则。更新不迁移运行批次，不自动重启gateway，也不会刷新正在运行对话已缓存的旧提示词；需要在后续对话重新加载技能及当前规则。

## 历史参考

现行专题参考承载当前有效经验；其余旧文件名保留为兼容跳转，过期正文不再作为指令。旧提示词、README、全部参考和旧批量脚本的原始字节及SHA审计保存在项目`artifacts/hermes-liveclip-skill-refresh-20261127/`。追查历史时按审计找证据，不能重新执行旧恢复配方。
