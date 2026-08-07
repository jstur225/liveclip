# 飞书 docx API 实测笔记（2026-08-07，裸 HTTP）

`pipeline/feishu_sync.py doc` 子命令 + `pipeline/topics.py build_review_blocks` 的实现依据。
以下全部为**实测**结论，官方文档（open.feishu.cn，本机网络被拦）与 SDK 源码交叉验证。

## 关键事实

| 项目 | 结论 |
|---|---|
| 文档访问 | 文档「组织内可编辑」时，应用 tenant token 天然可读写，**不需要**把应用加为协作者；分享搜索框搜不到应用是正常的 |
| 根块 | page 根块 `block_type = 1`（不是 34）；`GET /docx/v1/documents/{id}/blocks` 首块即它，`block_id` 通常等于文档 token |
| 块类型 | text=2，heading1=3，heading2=4（按 block_type 数字，勿与「文本元素」混淆） |
| 批量删除 | `DELETE /docx/v1/documents/{id}/blocks/{page}/children/batch_delete`，body `{"start_index":0,"end_index":n}`。**POST 会 404** |
| 写入 | `POST .../blocks/{page}/children`，body `{"children":[...]}`，每批 ≤50 块；app 自建文档（`POST /docx/v1/documents`）同样可写 |
| 样式位置 | `text_element_style` 必须嵌在 **`text_run` 内部**；放在元素层（text_run 的兄弟）会被**静默忽略**（不报错但样式不生效） |

## 样式字段（text_run.text_element_style）

- 布尔字段：`bold / italic / strikethrough / underline / inline_code` — 创建时可用
- **`background_color` / `text_color` 是数字枚举码**（Integer），不是 `{red,green,blue}` RGB 对象！
  - 传 RGB 对象 → `99992402 field validation failed`
  - 数字码 1-12 实测全部可写可回读
  - **3 = 黄色**（用户实测确认，作为审阅稿重点词背景高亮）
  - 官方/SDK 无公开的码-色映射表（SDK 枚举只有 LIGHT*/DARK* 名字，无数字）——需要时按实测
- 标题更新 `PATCH /docx/v1/documents/{id}` body `{"title":...}` → **400 1770001**（wiki 文档与应用文档均复现），暂时无解；不影响正文

## 流程要点

- `doc` 子命令：非空文档默认拒绝覆盖，`--wipe` 显式确认；先 DELETE 清空再分块 POST
- 审阅稿内容行高亮：`_highlight_segments` 贪心最长优先、不重叠逐字匹配该行的高亮词表；
  词表 = 语义 plan keywords + 片段高频实词（jieba 分词，≥3 次且 ≥2 行）+ 无命中行的兜底实词
  （`_clip_word_freq` / `_line_highlights`），实测内容行覆盖率 ~79%（剩余为纯填充/转写坏句）；
  标题/来源行不高亮
- 创建接口接受全部 12 个数字码（1-10 实测），与块创建同一 POST 一起发即可，无需二次更新
