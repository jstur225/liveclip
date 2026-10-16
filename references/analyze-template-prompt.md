# 封面模板分析提示词

将以下提示词和参考图一起发送给能看图的 AI 模型（如 Claude、GPT-4o、Gemini 等）。

---

## 提示词

请分析这些短视频封面参考图，输出一份完整的设计系统文档。

### 输出格式要求

请严格按以下结构输出，使用 Markdown 格式：

```
---
version: 1.0
name: [模板标识符，如 WH-01，用2-4个字母+数字]
name_cn: [中文名称，如"白色简约"]
description: [一句话描述风格定位]
---

## Overview

[2-3段描述：风格定位、适用场景、视觉特征]

## Colors

### Brand and Accent Colors

| Token | Value | Role |
|---|---|---|
| [token名] | [hex值] | [用途] |

### Surface Colors

| Token | Value | Role |
|---|---|---|
| [token名] | [hex值] | [用途] |

### Text Colors

[描述主标题、副标题、装饰文字的颜色规则]

### Gradients and Effects

[描述渐变、光效、装饰效果]

## Typography

### Font Families

[描述各元素使用的字体风格：标题、正文、装饰字]

### Type Scale

| Token | Size | Weight | Line height | Letter spacing | Usage |
|---|---|---|---|---|---|
| [如 main-hook] | [字号px] | [字重] | [行高] | [字距] | [用途] |

### Typography Rules

[排版规则列表]

## Layout and Spacing

### Grid and Containers

- Canvas: 1080x1440, 3:4
- [安全区域、主体位置、标题位置等]

### Spacing System

| Token | Value | Usage |
|---|---|---|
| [xs/sm/md/lg/xl] | [数值] | [用途] |

## Component Styles

### Subject layer
[人物主体的处理方式]

### Main hook
[主标题的样式和位置]

### Supporting line
[副标题的样式和位置]

### Background
[背景处理方式]

### [其他装饰元素]
[如有额外装饰元素，在此描述]

## Do's and Don'ts

### Do
- [允许的做法]

### Don't
- [禁止的做法]
```

### 分析要点

1. **颜色提取**：从图中提取主要颜色的 hex 值，包括背景色、文字色、装饰色、强调色
2. **字体风格**：判断是衬线/无衬线/手写/艺术字，是否有立体效果、描边、阴影
3. **布局结构**：标题位置、人物位置、装饰元素位置、阅读顺序
4. **装饰元素**：是否有几何图形、线条、光效、纹理、边框等
5. **层次关系**：哪些元素在前、哪些在后、如何制造纵深感

### 额外输出

分析完后，请额外输出：

```yaml
# 变体指令（3个差异化方向）
variants:
  - id: v1_[名称]
    instruction: [这个变体的特点描述]
  - id: v2_[名称]
    instruction: [这个变体的特点描述]
  - id: v3_[名称]
    instruction: [这个变体的特点描述]

# 适用场景
suitable_for:
  - [适合的内容类型1]
  - [适合的内容类型2]

# 不适用场景
not_suitable_for:
  - [不适合的内容类型1]
```
