# V1、V2与草稿旁路

以项目当前HERMES.md、docs/LIVECLIP_WORKFLOW.md和控制器动作为准。多视频各建批次，保存素材、群/IP、真实制作指令和返回ID的对应关系。后台同一动作只启动一次；独立批次可继续，所有草稿共享既有串行队列。

## 旧V1保留

新素材显式传--workflow-version v1时使用；已有V1及无版本字段的历史批次继续原契约。原转录/纠错/母片裁决 → 选题审核/标题/高光/选题字幕复核 → 等老师选题 → 等人工字幕终稿 → 正式制作与封面回写。历史批次按manifest契约，不因新文档改写旧批次。

## 正式V2：新素材默认

新登记不传版本参数即使用V2，不要求用户再说“测试V2”；显式--workflow-version v2-test也有效。上游沿用原正式流程，随后按控制器执行：

| step | 作用 |
| --- | --- |
| formal_v2_prepare_drafts | 现有独立整句删留、草稿字幕回填、精确60秒检查 |
| formal_v2_draft_titles | 在贴片预检前完成通过项标题语义分行及重点词，按pipeline.review_draft_title_layout的prepare/dry-run/apply执行，不改写标题、不生成字幕批准产物 |
| formal_v2_draft_stickers | 只审核通过项的本条十帧、真实ASS及贴片 |
| formal_v2_render_drafts | 串行720P编码、上传审核草稿、附件回读 |
| formal_v2_video_review | 全部上传后wait_human，等老师和剪辑看视频并改“内容” |
| formal_v2_running | 跟踪原进程，不重复派发 |

“选题好了”和“字幕精修好了”仍分别确认选题及字幕。人工改稿不回退重跑AI识别或草稿；V2草稿完成记录不等于人工批准，不自动覆盖“内容”，不调用旧草稿二识handoff。新轮次不能复用旧轮草稿记录。具体断点以项目docs/FORMAL_V2_TEST.md为准。

## V1显式草稿旁路

只有用户明确要求的批次或recordId才运行：独立清理prepare/run/apply --publish → review_draft_duration --publish → 原贴片prepare/dry-run/apply → review_draft --publish。所有步骤范围一致，历史review-dir沿用。

草稿使用“草稿字幕”，不新增二识、不做正式静音清理和封面、不推进母批次正式阶段。原二识缓存只保留真实历史证据，未运行不能写成已通过。正文时长不计前置高光，精确不足60000ms淘汰并回填AI弃选，恰好60000ms可继续；后续仅传通过项，全部淘汰或无通过项停止。不得伪造独立worker收据。

已有子进程收据、发布凭证和上传token按程序复用。失败报告区分待审核、未完成上传、时长淘汰和技术事故；不把任何一个失败改成自动无贴片、旧正文或已人工批准的降级输出。
