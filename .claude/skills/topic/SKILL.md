---
name: topic
description: DeepSeek 选题手册（审阅稿 U 编号契约、plan 结构、keywords 要求、preflight 校验）。选题 agent 用。
---

# 选题手册

## 产出契约（三个文件）

- `semantic-plan.json` —— 机器可读计划（渲染用）
- `选题审阅稿.md` —— 本地存档；**审核台在飞书文档**（`feishu_sync doc`）：
  `## D{N}｜主标题：结论` + 来源行（集数/时间范围/时长/字数）+ 逐句 `[HH:MM:SS] 内容`
  ；内容行重点词**背景色高亮**（黄色，`text_element_style.background_color = 3`，数字枚举码，
  嵌在 text_run 内；不是加粗、不是 RGB——详见 docs/archive/feishu-docx-notes.md）
  ；人工读文档回复「选 1,3,5…」完成筛选
- `feishu-rows.json` —— 表格行快照（audit，人工可选在表格里勾）

## 输入契约：语义审阅稿.md

- 每行一句：`- [U0000] [HH:MM:SS.mmm - HH:MM:SS.mmm] 文本`
- **U 编号是最终计划唯一允许引用的边界标识**（0 基，U0000 = 第 0 句）
- plan 只准引用 U 区间，不许引用具体时间

## 输出契约：semantic-plan.json

每个元素：
```json
{
  "index": 1,
  "title": "短视频标题，中文 15 字以内",
  "titleLines": ["完整的话题行", "完整的结论行"],
  "coreViewpoint": "一句话核心观点",
  "keywords": ["重点词1", "重点词2"],   // 2~6 个，必须逐字出现在该片段原文，用于字幕高亮
  "startUtteranceIndex": 0,
  "endUtteranceIndex": 12,
  "hook": {"startUtteranceIndex": 5, "endUtteranceIndex": 6, "appeal": [...], "reason": "..."}
}
```

## keywords 规则（驱动字幕高亮）

- 2~6 个重点词/词组，每个 2~12 字，不含标点
- **必须逐字出现在该片段 U 区间原文中**（preflight 会过滤掉原文没有的词，保证高亮一定有效）
- 宁可少给，不要给原文没有的词
- 注意：飞书审阅文档的高亮比字幕密得多——`build_review_blocks` 在语义 keywords 之外，
  还会加片段高频实词（jieba 分词，≥3 次且 ≥2 行）并给无命中行兜底选本行实词（基本每句都有黄底）

## 选片标准

- 每个片段是一个「完整观点」：向前补齐背景，向后读到论证/案例/回扣完成
- **至少 1 分钟（60 秒以上），最长 3 分钟**；相邻片段不重复；题材/观点尽量多样（preflight 硬过滤 <60s，跳过并警告）
- 优先：强观点、干货、情绪高潮、互动爆点、金句、反转

## preflight 校验（模块内）

U 区间越界/倒置、title 为空、titleLines 非 1~2 行、hook 落在正文外 → 跳过该条；全部无效则终止。有效 <15 条自动放大重试一次（全量模式）。
