# liveclip 项目日志

> 项目运行情况流水账：时间线、当前状态、关键决策、待办。与 CLAUDE.md（操作手册）互补，改完流水线后记得在这里追加一笔。

## 项目概况

把直播/访谈/长视频切成可发布的观点短视频：本地转录 → （可选）AI 纠错 → AI 选题 → 飞书/文档式人工勾选 → 渲染成片。五个环节各自独立 agent + skill，中间产物落 `jobs/<batch-id>/`，由 manifest 状态机驱动（`created → transcribed → corrected → planned → awaiting_selection → selected → rendered`）。

## 时间线

### 2026-08-06 ~ 08-07 上午：重构落地

- 旧项目（`D:\ai\自动剪辑\newcut-video-clipping\`，单文件巨石 + 中文路径）→ 新根 `D:\ai\liveclip\`（全 ASCII），五环节拆分，产物与状态机落 `jobs/<batch-id>/`
- 渲染引擎原样迁移，4 个历史渲染 bug（afade、transition durationMs、0 时长黑场、escapeFilterPath）保留修复不回退
- 飞书集成：应用建好、选题表接线、docx 审核台打通（裸 HTTP，block 类型/样式枚举实测记录在 `docs/archive/feishu-docx-notes.md`）
- 模型：faster-whisper-small（CPU int8），初始约定由 DeepSeek 纠错兜文字质量

### 2026-08-07 下午：实拍素材端到端（83 分钟杭州沙龙视频）

1. **审阅稿高亮**（1ba725c → 06ee343 前身）——关键词高亮从 33% 覆盖逐步做到 79%（491 个背景色 run）；高亮样式最终定为 `text_element_style.background_color = 3`（黄色）
2. **渲染时长 bug**（2e6cbc2 + 33bb119）——VFR 源上 149s 计划渲染出 730s 片：定位为「单段加 fps 滤镜再 concat」放大时长；修复=per-segment 不加 fps，concat 后统一转 CFR；列入 CLAUDE.md 不可回退清单
3. **D1 成片**——6 条选题（b53f）中用户只勾第 1 条「行业头部的责任」，渲染 149.76s 成片，字幕上移 30% + 蓝色关键词高亮，时长验证通过
4. **字幕错字专项**（ea2af2f）——用户反馈「字幕识别还不少错」：定位为 DeepSeek 纠错太保守，漏掉明显同音字（审棍→神棍、生育→声誉、税户→税务、公寓→公域 等）
   - 单轮 → 三轮：常规 + 上下文 few-shot（邻句 ctx + 示例，实测无示例 0/21、有示例 13/21）+ 整段通读（50 句窗口，税户/公域只有这轮抓得到，单轮修 22 处）
   - 三轮共用 1:1 字数不变式（`_apply_one`），任何一轮字数不符只丢那一句
   - D1 字幕修好 ~20 处，成片重渲染；另 3 处人工确认修正（能教的吗/信源/搜得到）走 `_apply_one` 同路径
   - 结论：剩下 10 处（取剑/长老外/科兰大极高/三脚下三腰 等）是 small 模型的纯识别垃圾，**文本纠错无解**
5. **ASR 升级拍板**（be5ca2c）——用户确认换 faster-whisper-large-v3-turbo（1.6GB，ModelScope `pengzhendong/`，CPU 转写约 2x 实时）；`WHISPER_MODEL` 可覆盖（.env），默认大模型，small 保留可回退
6. **纠错环节默认跳过**（916f0cd）——用户拍板：large-v3-turbo 转写质量足够，流程不再需要纠错；转写完直接 `update_manifest(stage="corrected")` 过门，correct.py 保留为按需回退手段
7. **选题合并修复**（cae953e）——DeepSeek 单轮只出 4 条且方差大：重试结果原来是「直接覆盖」首轮（实测丢 3 条好选题），改为按起点句号合并取并集 + 重叠≥60% 留更长版去重；重跑容忍判断 `<=`→`<`（已到 planned 时同级 advance 会抛错）。3 轮累计 15 条 → 去重后 9 条
8. **审稿双台：飞书文档（阅读）+ 飞书表格（勾选）**（2026-08-07 用户拍板，两次纠正：先纠本地审稿、再纠 docx 被我降级为可选）——文档 = 完整稿子逐句时间轴全文 + 重点词黄色高亮（`background_color=3` 嵌 text_run，词源=语义 keywords+片段高频实词），`doc` 子命令支持 `--create` 自建文档（实测 `POST /docx/v1/documents` 可写），链接存 manifest artifacts.reviewDocUrl；表格 = 9 列定稿格式（补建 核心观点/重点词 列）；协议已写入 CLAUDE.md / human-selector / feishu-bitable skill
9. **新增词义替换环节（sanitize）**（2026-08-07 用户设计拍板）——纠错之后独立成环（不可塞进纠错：目标相反、1:1 不变式冲突、需审计可见）：双通道 = 用户词表直替（`config/highrisk_words.json` pairs，确定性）+ DeepSeek 按 direction 识别词表外风险词（**词表不能完全包含，AI 是主路径，词表是方向种子**）；只改句内文本不动时间轴；替换点审阅稿加粗标注；stage 链插入 `sanitized`（在 corrected 与 planned 之间，纠错跳过时直接吃转录产物）
10. **manifest 镜像到飞书「批次进度」表**（2026-08-07）——`feishu_sync init` 幂等建表（批次/环节/状态/进度/更新时间/说明）+ `mirror` upsert；transcribe 转写中每 50 段自动上报百分比（未配置凭据静默），远程看进度（参考 channels_download 的 Base 数据中枢思路，liveclip 保留本地 manifest 为主、飞书镜像为辅）

## 当前状态（2026-08-07 傍晚）

| 批次 | 状态 | 说明 |
|---|---|---|
| b20260807_141518_9b16 | rendered | 早期验证批次（2 条选题） |
| b20260807_142052_b53f | rendered | D1 主批次：6 条选题勾 1 渲 1，三轮纠错 + VFR 修复的验证对象 |
| b20260807_144202_14f3 | awaiting_selection | 20 条选题批次，尚未人工勾选 |
| b20260807_171919_1566 | awaiting_selection | **large-v3-turbo 重转写**（3604 句）→ 跳过纠错 → 9 条选题 → **双台已推**（表格 9 行 + 阅读台文档），等用户勾选。注意：sanitize 环节上线前已完成选题，用户填好词表后可重置重跑 |

进行中：`b20260807_171919_1566` 9 条已推飞书表格（https://feishu.cn/base/SC2lbv883aechhsxrEAcVRbenXd 按批次过滤），等用户在表格勾选后回复「选好了」→ `pull --wait` → 复核 → plan → 渲染。

## 关键决策记录

1. **全 ASCII 路径**——Windows/libass 打不开非 ASCII .ass 路径；新增文件名只用 ASCII（本文件名字即为例）
2. **1:1 非标点字数不变式**——词级时间戳按字符对齐，纠错只换字不增删；破坏即字幕错位（三轮纠错共同遵守）
3. **VFR 源绝不在单段加 fps 滤镜**——会放大 concat 输出时长（149s → 730s 实测）；fps 只能加在 concat 之后
4. **高亮样式**：`background_color` 是整数枚举码（3=黄色），不是 RGB 对象；样式嵌 `text_run` 内部否则静默失效
5. **字幕 MarginV = 屏高 30%**（1080x1920 → 576），keywords 高亮结束色 = Default 主色
6. **ASR 用 large-v3-turbo**（2026-08-07 用户拍板）——small 的识别垃圾文本纠错救不回来，只能换更大模型从源头减少
7. **纠错默认跳过**（2026-08-07 用户拍板）——large-v3-turbo 后流程简化为 转录→选题→勾选→渲染；纠错保留为按需回退
8. **产物不可变 + 状态机拒绝回退**——改 plan 只经 plan.py；重跑某环节用 `update_manifest(stage=...)` 显式重置（如重跑纠错：rendered → 置 transcribed → correct.py → 置 selected → render）

## 已知问题 / 待办

- [ ] `b20260807_171919_1566` 用户表格勾选后：`pull --wait` → 复核 → `plan.py` → 渲染成片
- [ ] `config/highrisk_words.json` 词表待用户填（pairs + direction 可按需调整）——填好后对 1566 重跑：`update_manifest(corrected)` → sanitize → 重选题 → 重推双台 → 用户再审
- [ ] 老批次（b53f/144202）未跑 sanitize，如有需要按「重跑」流程补
- [ ] 旧批次 `b20260807_142052_b53f` 未勾选的 5 条主题（D4/D9/D15/D19/D21）与 `b20260807_144202_14f3` 的 20 条选题——用户可随时从审阅稿继续勾
- [ ] 旧批次 `b20260807_142052_b53f` 仍剩 10 处 small 模型识别垃圾字幕（取剑/长老外/科兰大极高/三脚下三腰/很就疑难/做教/策略交络）——large-v3-turbo 重转写后自然消失，无需处理
- [ ] 草稿文档清理：飞书颜色卡测试文档（Mf9edguOroP5O2xOEghciro3nq4）
- [ ] 飞书 docx 标题更新 400 1770001（`PATCH /docx/v1/documents/{id}` title 字段）无解——不影响正文，暂搁置
