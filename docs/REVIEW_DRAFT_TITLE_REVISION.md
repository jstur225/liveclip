# 已上传V2审核草稿的标题修订

用户明确要求修改已上传草稿标题并重新渲染时，使用 `pipeline.review_draft_revision`。本入口处理诊断交接中的明确请求，不通过回退阶段、重跑选题、改旧清理指纹或原V2上传状态实现。初次prepare要求当前诊断及awaiting_selection断点；每次操作使用同一个request-id续跑。

## 保留范围

- 原review-draft-report.json、formal-v2上传凭证、字幕清理任务/逐句决定/原始独立worker收据、旧媒体保持；新产物在 `jobs/<batch>/draft-title-revisions/<request-id>/`。
- prepare逐条GET当前记录，与旧草稿输入及本地发布文案快照比较。发现正文、标题、短标题、描述或其他绑定信息已经人工修改，停止而不覆盖；需要单独明确该条修订范围。
- 复用字幕清理必须先用原标题/正文验证实际历史worker收据，再证明旧稿和本次基础计划的正文、删留、高光及时间轴完全相同。新标题另存修订绑定，不改旧条目、taskFingerprint或entryFingerprint。
- DBS只读取草稿实际保留的句子生成文案，禁止用被清理删除的内容支撑新标题。三个发布字段作为一组，视频描述使用最终主标题和原有标签策略。
- 重新完成共享正式分行、重点词规则，以及本次十帧、真实ASS和贴片检查。预览为plan-only，不算已编码。修订不自动关闭贴片，不生成/冒用人工字幕批准。
- 发布先上传文件，成功后再次检查远端，再只写标题、视频号短标题、视频号视频描述及追加审核草稿附件；上传失败时可见文案保持。正文、草稿字幕、账号、状态等人工字段不写；逐次写前比较、写后回读，写入结果未知先读回，不盲重试。当前API没有跨读写的事务锁，不能声称能原子阻止他人同时改同一标题字段。
- 附件挂载以写前真实可见列表追加，不传replace_previous，不删除其他token；列表未返回的历史token只归档，不擅自恢复。旧附件在接口不可见时，不把“保留旧本地视频/token凭证”宣称成“远端仍有旧附件”。

## 操作顺序

```powershell
python -m pipeline.review_draft_revision prepare --job <batch> --request-id <request> --incident-id <incident>
python -m pipeline.review_draft_revision generate --job <batch> --request-id <request>
python -m pipeline.review_draft_revision layout --job <batch> --request-id <request> --proposals <JSON路径>
python -m pipeline.review_draft_revision prepare-visual --job <batch> --request-id <request>
python -m pipeline.review_draft_revision apply-visual --job <batch> --request-id <request> --dry-run
python -m pipeline.review_draft_revision preview --job <batch> --request-id <request>
# 看本条真实ASS和十帧，必要时修正本次视觉提案，再dry-run/apply
python -m pipeline.review_draft_revision apply-visual --job <batch> --request-id <request>
python -m pipeline.review_draft_revision render --job <batch> --request-id <request>
# 核对实际输出帧、完整解码及媒体SHA，记录visual-qa.json
python -m pipeline.review_draft_revision publish --job <batch> --request-id <request>
```

layout提案为数组，每项填写index、lines、highlightPhrase和reason，不改标题文字。视觉提案及机器约束与原review_draft_sticker相同，但文件位于本次修订目录；prepare/apply/load共用同一个实现。预览可使用dry-run的暂拟贴片决定，不写布局批准结果；正式render要求已完成本次视觉apply。

模型达到原有格式重试上限后，不追加隐藏模型重试。Codex或已授权Hermes可在本次titles.json提案中做必要字数/语义排版校正，但必须保留worker原始收据及编辑前副本，用editorCorrection/editorCorrections记录操作者、原文、改文和原因；校正后的三个字段仍通过同一字数、原话、titlePlan及字段一致性校验。不能修改旧字幕清理指纹或伪称编辑后文案来自原模型。数值等值写法、语义切点等整理不能改变数字的量级、条件或正文事实。

visual-qa.json必须绑定requestFingerprint与renderReportFingerprint，passed=true；items覆盖所有recordId，每项绑定真实mediaSha256及至少四个不同路径的输出帧（path、sha256，建议记录播放时间）。发布前再次校验媒体与帧文件，不接受单纯“子Agent说完成”。

发布报告在修订目录保存，新旧文案、原附件快照及每条上传/挂载状态均可审计。全部完成后由实际修复者使用原有resolve-incident入口记录处理结果（Hermes须加--resolved-by Hermes），恢复到V2视频人工审核节点，执行其返回的reconcile同步机器进度及批次镜像，并回读确认其他字段不变；机器制作进度与人工选题状态分开记录。不自动确认选题、字幕或开始1080P正式制作。
