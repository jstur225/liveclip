# 当前任务与提案

没有长期固定的JSON配方。每次prepare后完整读取本轮task及预填proposal，按其schema、可选值、候选和指纹填写；不从历史示例复制version、sourceFingerprint、坐标或已批准标记。

| 任务 | 谁决定什么 |
| --- | --- |
| correction / correction_audit | 按当前任务纠错及独立漏错复核，不删有声文字 |
| isolated_topics / topic_review | 控制器派发独立进程；总控不伪造候选或复核收据 |
| title_agent / 正文优先title生成 | 读取项目完整DBS方法，按受众、原文数字/强句、角度与原句比较、自然措辞、兑现检查执行；同次代选并只提交一组主/短标题，titlePlan记录实际原话及取舍。描述由程序组装，不另派传播复审；格式修正沿previousResult保留已选方向和合格字段 |
| title_layout / review_draft_title_layout | 保留原标题，按requiredLineCount选择语义分行与标黄词；草稿布局不代表人工字幕批准 |
| teacher_sticker / review_draft_sticker | 逐条看帧，选择本任务合法尺寸、左右位置、字幕带并填写真实净空证据 |
| review_draft_subtitles | 通过既有run入口让独立worker逐句keep/remove；不接受总控自填成功证明 |
| xingzuo_cover | 完整读取当前外部Skill与本轮方案/生产任务，不套旧模板schema |

普通Agent/cover_planning任务先核对任务是否属于本轮，缺失或过期时prepare，再看完整输入、填提案、dry-run、apply、post-success、next。纠错提案逐项核对当前schema要求的原文及改文（包括需要的originalText）与对应源句一致，避免整批因缺字段被拒；不得改动受保护的词段。dry-run拒收时只按报错修正本轮允许的提案并重新校验，不删除保护词或修改输入/任务指纹“配平”。后台apply要等同一进程真实成功后再post-success。

cover_production是生产特例：完整读取不可变任务与声明的外部Skill，runnerCommand生成/恢复，按当前Skill完成真实视觉与独立审核并record-qa，再finalizeCommand、post-success、next。没有普通prepare/dry-run/apply字段，不手填proposalFile指向的生产状态文件。wait_human带syncCommand时先执行一次再等人。

长稿可按当前任务允许的窗口组织审核，但每窗须有真实覆盖证据；跨分区窗口必须合起来覆盖全部句子。合并按U编号去重、检查遗漏，只由总控统一写正式提案，不能让多个执行者同时覆盖同一文件。不能用“子Agent说完成”代替原始结果、源与词表指纹检查。

独立流程已由程序run时直接调用该入口，不再额外派一套重做；付费超时沿原task-id/断点查询。用户数量或完整口播要求与已应用结果不符时先核对范围和契约，实现错误按[self-repair.md](self-repair.md)修复，确需业务决定再交总控，不改候选与机器计划模拟通过。
