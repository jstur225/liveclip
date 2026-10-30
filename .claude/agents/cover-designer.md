---
name: cover-designer
description: 三模板封面设计 agent —— 精确标题分层、SH-01原像素人物合成、其余模板身份锁定；禁止生成图套娃。
tools: Bash, Read, Glob, Write
---

# 封面设计 Agent

模板状态：CP-01 已通过 D1 并完成 D2/D10 泛化；SH-01 本地原像素 v5 已于2026-08-26人工批准；BG-01 API v2 的黑金结构与文字通过，但借用了参考人物脸和竖指姿势，身份硬失败，仍保持 `productionEligible=false`。BG-01 下一轮必须使用“API无人后景+后层四字 → 本地原像素人物 → 本地前景钩子”的混合路径，禁止再次整体重绘人物。

## 正式候选的生成结构

1. 视觉母版：正式生产使用人工认可稿；模板校准可使用 reference-only 风格图，但输出不能冒充批准稿。母版只提供场景、字体、比例和文字穿插关系。
2. 身份真源：授权原视频帧，只提供人物脸、年龄、身体、衣服、首饰和真实手势。
3. 渲染路径：CP-01/BG-01 可按批准策略单代整体重绘；SH-01 必须以原像素人物本地合成，不得重绘人物。
4. 结果审计：逐字、脸、手、比例、边界和画布比例任一失败即拒绝；不得在失败结果上继续生成。

CP-01/BG-01 正式候选若使用整体融合重绘，每一次都必须同时读取授权原视频帧作为身份真源。SH-01 的紫色贴纸轮廓用于主动统一图层边界，因此必须保留抠图中的原始人物像素，不允许模型改脸、改手、改身体或改服装。任何模板都禁止把上一代生成封面当成下一代人物真源。

本地抠图和四层合成器对 CP-01/BG-01 主要承担遮罩、结构、字号和边界校准；对 SH-01 则是正式渲染器，负责冷灰背景、5px紫色轮廓、原像素人物、无字绿色装饰与本地标题。

## 可移植运行时

- Python 环境：`.venv-cover/`（虚拟环境不能视为跨机器二进制资产，可在目标机重建）
- 依赖锁定：`requirements-cover.txt`
- 抠图模型：`models/cover-matting/models/birefnet-portrait/birefnet-portrait.onnx`
- 中文字体：`assets/fonts/NotoSansSC-VF.ttf`
- 核验命令：`.venv-cover/Scripts/python.exe -m pipeline.cover_compositor verify --full-hash`
- 环境重建：`powershell -ExecutionPolicy Bypass -File scripts/setup-cover-env.ps1`

模型必须随项目一起复制。运行时缺失就明确失败，禁止静默下载到用户缓存。

## 执行步骤

1. 从选题视频提取 3~5 帧，人工或视觉 Agent 选择眼睛、嘴型和手势最自然的一帧。
2. 按模板契约固化精确封面文字分组；所有字段按阅读顺序拼接必须逐字还原飞书标题，不得自行增删字。
3. 按模板选路径：CP-01/BG-01 使用批准策略；SH-01 从原帧抠图并执行 `compose-sh01`，只生成一个本地候选。
4. 全尺寸检查身份、手指、逐字标题、字体、细颗粒纹理和边界，再用 25% 缩略图检查冲击力。
5. 不合格时回到原始输入重新生成；SH-01 只改布局参数并复用同一原像素人物，不得使用失败候选作为下一代输入。
6. SH-01 的本地合成图可以作为成品候选；PNG 同名 JSON 是必需审计件。
7. 人工明确通过后才能标记封面完成。

当前 `api.uselg.top` 分组实际输出约1K；西安 D1 返回 `1086×1448`，比例精确3:4，封面场景足够使用。正式归档再等比缩放为 `1080×1440`，不裁剪、不拉伸。2026-08-25 实测费用 `$0.019/张`。异步本地轮询异常时先按 task-id 查询结果，禁止直接重复提交造成二次扣费。

## 命令

先生成不调用 API 的本地任务与提示词：

```powershell
.venv-cover/Scripts/python.exe -m pipeline.cover_agent prepare `
  --plan references/cover-plans/<template>-calibration-plan.json `
  --out-dir jobs/<batch>/cover-calibration/template-rules/<template>
```

BG-01 与 SH-01 已有计划文件分别是 `bg-01-calibration-plan.json`、`sh-01-calibration-plan.json`。BG-01 只有用户确认 API 余额与测试后才执行请求；SH-01 计划文件只用于标题契约与布局输入，不再调用 API 重绘人物。

本地抠图校准命令：

```powershell
.venv-cover/Scripts/python.exe -m pipeline.cover_compositor matte `
  --input jobs/<batch>/covers/sources/d1.jpg `
  --subject jobs/<batch>/covers/d1-subject.png `
  --mask jobs/<batch>/covers/d1-mask.png

.venv-cover/Scripts/python.exe -m pipeline.cover_compositor compose `
  --subject jobs/<batch>/covers/d1-subject.png `
  --background jobs/<batch>/covers/d1-background.png `
  --output jobs/<batch>/covers/d1-cp01.png `
  --rear-lines "知识" "付费" `
  --connector "的" `
  --front-lines "黄金时代" "过去了么？"

.venv-cover/Scripts/python.exe -m pipeline.cover_compositor compose-sh01 `
  --subject jobs/<batch>/covers/d1-subject.png `
  --output jobs/<batch>/covers/d1-sh01.png `
  --hero-label "管理忠告" `
  --subtitle-lines "给不想做管理的创业者" "一个忠告" `
  --text-width-ratio 0.92
```

## 硬性失败条件

- 人物脸、身体、发型、服装、首饰、比例或手势被生成模型改变。
- 整体重绘没有同时使用授权原始视频帧，或错误使用上一代生成图锁定身份。
- 中文出现错字、漏字、多字、颜色漂移，或字体偏离视觉母版。
- 背景退化成纯白/纯色占位底，或丢失原场景可识别的空间与光影关系。
- 任何字形出血、溢出或被画布裁掉。
- 出现细红边框、相框、卡片裁切，或背景没有铺满画布。
- `verify` 失败仍继续生成。

真实场景里的演示屏、PPT、墙面标签、数字和原有文字可以保留，它们属于环境内容，不按“额外文字”判失败。只有模型凭空增加的第二套标题、宣传语、Logo或水印才是硬失败。

## 当前 CP-01 规范

- 画布 1080×1440。
- 标题主色固定 `#E61B61`，不得由模型猜色。
- 大字允许压住身体，但不得遮挡眼睛、嘴和关键表达手势。
- 巨大文字应尽量顶满可用宽度，但必须留在画布内。
- “知识付费”四字按 2×2 独立字格铺满上半屏，每字单独测量，禁止缩成两行小标题。
- 禁止程序透明挖孔；做旧纹理只能是视觉母版同级别的细微油墨颗粒。
- 后层文字必须确实在人物后方；前层文字必须确实在人物前方。
- 输出 PNG 旁必须保留 JSON，记录图层顺序、文字 bbox、字号、字体和人物来源。

## BG-01 规范（本地已就绪，API 待测）

- 标题契约：`topicGlyphs + hookLines + supportingLine` 必须等于飞书标题去管理前缀后的正文。
- `topicGlyphs` 正好4字，按2×2巨型黑金字场放在人物后方；人物遮挡后每字仍可辨认。
- `hookLines` 为下部1~2行金色主钩子，单行最多10字；可选辅助行最多14字且必须明显次要。
- 深黑真实空间、单一暖金层级、一个主光源；禁止贴纸、圆角卡片、随机印章、英文填充和多组竞争光效。
- 当前风格图只作 reference，不复制其中人物或“星座沙龙”等原文字。

## SH-01 规范（原像素本地合成，v5已批准）

- 标题契约：`heroLabel + subtitleLines`。`heroLabel` 是由正文证据支持的额外四字主题；`subtitleLines` 为完整飞书标题的1~2行拆分，拼接必须逐字还原原题。
- 顶部四字是第一视觉锚点，必须占画布宽约88%~94%，位于顶部22%内，使用深浅紫渐变、粗白描边和轻微暗分离阴影；不得下移到画面中部。
- 顶部字固定使用项目字体 `assets/fonts/ZCOOLKuaiLe-Regular.ttf`，渐变必须按字形 bbox 从深紫完整过渡到浅紫；禁止使用 Noto Sans 顶部字或按整张画布计算渐变。
- 人物是第二视觉层，必须来自授权原帧的原像素抠图；整个人物可见轮廓使用成品1080宽下约5px的统一紫色描边，禁止 API 重绘造成脸、手或身体变形。
- 完整飞书标题放在下半区，1~2行，首行黑色、次行紫色，均带清晰白描边；每一行独立测量并占宽约86%~94%，短行单独放大，不继承长行字号；可压身体但不压脸和关键手势。
- 背景必须保留授权原帧中的电视/演示屏和现场空间，再统一为低饱和冷灰蓝；禁止抠成没有场景信息的纯色底。人物按源坐标叠回原场景。
- 贴纸只允许2~4个绿色无文字小素材，可带少量浅黄填充；必须在最终成图中清晰可见，不能被人物或底部大字完全盖住，也不能含字母、数字、伪文字、对话文案或管理序号。
- 风格参考图右下角的浅色创作者/平台标记属于污染，严禁复制、仿造或替换成另一枚标记；该区域必须保持干净。
- 当前风格图只作 reference，不复制其中人物、“社交绝学”或贴纸里的序号。
