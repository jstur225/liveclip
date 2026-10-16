---
name: cover
description: BG-01/SH-01/CP-01 封面手册——精确标题契约、SH-01原像素人物合成、其余模板身份锁定；禁止生成图套娃。
---

# 本地封面生成手册

## 目标

封面质量优先，但人物真实性与文字准确性是不可交换的硬门槛。CP-01 已批准，BG-01 尚待校准；SH-01 原像素人物本地合成 v5 已批准，母版固定为 `references/template-1/sh-01-approved-v1.png`。三模板都以原始视频帧为人物身份真源，SH-01 禁止把人物交给生成模型重绘。

## 项目内资产

| 资产 | 固定路径 |
|---|---|
| BiRefNet Portrait | `models/cover-matting/models/birefnet-portrait/birefnet-portrait.onnx` |
| 字体 | `assets/fonts/NotoSansSC-VF.ttf` |
| 依赖 | `requirements-cover.txt` |
| 执行模块 | `pipeline/cover_compositor.py` |

先运行：

```powershell
.venv-cover/Scripts/python.exe -m pipeline.cover_compositor verify --full-hash
```

缺模型或字体立即停止。模型只从项目路径读取，不允许下载到用户缓存。

## 人物规则

1. 只从授权原视频帧抠图。
2. 抠完整人物可见区域，不得只换脸。
3. CP-01/BG-01 抠图默认只用于结构和遮罩校准；SH-01 因具有统一紫色贴纸轮廓，正式结果直接使用原像素人物。
4. SH-01 禁止人物重绘；其他模板若整体重绘，必须同时读取原始视频帧，严禁使用上一代生成图作为人物身份真源。
5. 脸、手、年龄、身体比例或服装漂移时直接拒绝该代，不在该代上继续修脸或修手。

## API 边界

API 可用于 BG-01/CP-01 的一次身份锁定整体重绘：输入必须是原始视频人物帧 + 首轮认可视觉母版，输出后立即检查身份和逐字标题。SH-01 不调用 API 重绘人物；其背景、轮廓、装饰和文字由本地合成器确定性生成。

## 文字规则

- 中文全部用本地字体渲染。
- CP-01 主色固定 `#E61B61`。
- 每个文字块自动测量 bbox；任何字形越界即失败。
- 后字先画，人物再贴，前字最后画。
- CP-01 的四字主题按 2×2 独立巨字铺满画面上半部，不得缩成普通两行标题。
- 禁止透明挖孔、大洞、方洞和虚线缺口；只允许细微纸张/油墨颗粒。
- 原始场景中的屏幕、PPT、墙面标签、数字和文字允许保留；“无额外文字”只约束模型新增的封面标题、宣传语、Logo和水印。
- 允许前字覆盖身体，不遮挡脸与关键手势。
- 输出同名 JSON 审计，不能只凭肉眼猜字号和位置。

模板标题契约：

- CP-01：`leading + rear + connector + frontLines`。
- BG-01：`topicGlyphs + hookLines + supportingLine`；四宫格主题正好4字，主钩子1~2行。
- SH-01：`heroLabel + subtitleLines`。`heroLabel` 是 Agent 基于正文证据提炼的额外四字主题；`subtitleLines` 是完整飞书标题的1~2行拆分，拼接必须逐字还原原题。顶部四字固定使用 `assets/fonts/ZCOOLKuaiLe-Regular.ttf`，在字形 bbox 内完成深紫到浅紫渐变、粗白描边并占宽约88%~94%，禁止回退普通黑体；人物整圈约5px紫色轮廓；另加2~4个最终可见的无文字绿色小素材。每条副标题行独立测量到约86%~94%画布宽，短行自行放大，禁止两行共用字号。背景保留真实电视/演示屏和现场空间，只做冷灰蓝弱化，禁止清空成纯色底。

CP-01、BG-01 的分层拼接以及 SH-01 的 `subtitleLines` 必须逐字等于飞书标题去掉管理前缀后的正文。SH-01 的额外四字 `heroLabel` 必须能由正文证据支持，禁止仅为视觉效果发明不相关概念。

## 命令

先用 `pipeline.cover_agent prepare` 校验模板状态与标题分层。BG-01/CP-01 按批准策略生成候选；SH-01 先 `matte` 提取原像素人物，再执行 `pipeline.cover_compositor compose-sh01`，最后用 `pipeline.cover_agent qa` 做3:4技术审计。SH-01 的 JSON 必须同时满足 `person_repainted=false`、`subject_outline_px=5`，且每条副标题宽度比在86%~94%之间；技术审计通过即可按已批准母版进入后续人工内容验收。
