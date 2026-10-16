---
name: xiaohongshu-cover-maker
description: "Create bold Xiaohongshu/Rednote tutorial and AI-tool cover images from one or two uploaded portrait photos plus a topic. Use when the user wants a scroll-stopping Chinese social cover, 小红书封面, AI教程封面, 短视频封面, or thumbnail in the referenced style: dramatic person-centered scene, huge outlined Chinese title, vivid blue/orange/red palette, props, effects, and bottom checklist labels."
---

# Xiaohongshu Cover Maker

Create a high-impact vertical cover from 1-2 person photos and a topic. Prefer the existing `$imagegen` skill for bitmap generation/editing, then inspect the result and iterate until it reads clearly at phone-feed size.

For detailed style rules, read [references/style-system.md](references/style-system.md) when composing prompts or diagnosing output quality.

## Workflow

1. Gather inputs:
   - Required: 1 or 2 portrait photos, topic/theme.
   - Optional: target title, subtitle, 3-5 checklist labels, required object/logo/product, preferred scene.
   - If missing, infer concise Chinese cover copy from the topic instead of asking.

2. Choose a layout:
   - 1 person: center or slightly low-center, wide eyes/surprised or confident expression, hands/object pushed toward camera.
   - 2 people: side-by-side hero pairing, one expressive lead plus one contrasting co-star; keep faces unobstructed.
   - Reserve the top 25-35% for the main title and the bottom 10-18% for subtitle or checklist.

3. Generate or edit the cover:
   - Use the uploaded photo(s) as identity/face references.
   - Keep recognizable facial identity, but allow costume, pose, scene, props, lighting, and stylized retouching.
   - Generate a 3:4 vertical cover, usually 1248x1664 or 1024x1365 equivalent.
   - Ask for final Chinese text rendered directly in the image only if the generation tool supports reliable text. If text quality is weak, create the image with clean text-safe areas and add text in a deterministic editor or HTML/canvas layer.

4. Apply the house style:
   - Oversized top headline: 4-8 Chinese characters when possible, blocky heavy display font, orange/red/blue fill, thick white stroke, black/dark drop shadow, slight arc or perspective.
   - Main character: large face, crisp cutout edge/rim light, high contrast, expressive mouth/eyes, foreground hands or prop.
   - Scene: topic-specific, cinematic, saturated, energetic, with motion blur, sparks, glow, explosion, blue sky, stage lights, or fantasy/action backdrop as appropriate.
   - Foreground objects: tools, icons, book, trophy, laptop, flames, UI badges, logo-like tokens, or subject-specific props.
   - Bottom bar: 3-5 green check icons plus short benefit labels, or one large subtitle in orange/white with thick outline.

5. Verify and iterate:
   - Check title spelling, face recognizability, no text covering eyes/mouth, no cropped important hands/props, no tiny unreadable labels.
   - Zoom out to phone-feed size; the title, face, topic object, and payoff must be obvious within 1 second.
   - If the result is too clean, calm, empty, or poster-like, increase scale, contrast, clutter, expression, and foreground depth.

## Prompt Template

Use this as the base image-generation prompt, replacing bracketed parts:

```text
Create a vertical 3:4 Xiaohongshu cover in the same visual language as viral Chinese AI tutorial thumbnails.

Use the uploaded portrait photo(s) as identity reference for [one/two] main person(s). Preserve recognizable face identity and hairstyle cues. Transform the subject(s) into a dramatic [scene/style] about "[topic]".

Composition: huge top Chinese headline "[main_title]" occupying the top 25-35%, blocky heavy display type, [orange/red/blue] fill, very thick white outline, dark shadow, slightly arced/perspective. Main person(s) large in the center, expressive surprised/confident face, crisp cutout, rim light, hands or key prop pushed toward camera. Add topic props: [props]. Add energetic effects: [effects]. Bottom text: "[subtitle]" and/or green checklist labels: [checklist].

Style: saturated, sharp, high contrast, comedic-dramatic, phone-feed readable, Chinese creator tutorial cover, cinematic lighting, depth, foreground exaggeration, clean faces, no watermark.
```

## Copy Rules

- Main title: 4-9 characters, direct and curiosity-driven, e.g. `AI创作技巧`, `入门AI短剧`, `AI做工具`, `用什么AI工具`.
- Subtitle: 6-12 characters, concrete payoff, e.g. `新手入门3步完成`, `普通人也能做`, `不写提示词也能出大片`.
- Checklist labels: 2-5 characters each when possible, e.g. `剧本`, `人设`, `画风`, `分镜`, `剪辑`, `提示词`, `工作流`.
- Prefer simplified Chinese unless the user asks otherwise.

## Failure Fixes

- Text unreadable: simplify copy, enlarge letters, add thicker white stroke, use fewer words.
- Person too small: crop tighter, enlarge face and hands, reduce background detail.
- Output unlike reference: add "viral Chinese tutorial thumbnail, huge outlined title, exaggerated foreground hands, dense high-saturation cover design".
- Too generic/stock: specify exact props, scene, costume, pose, and visual joke from the topic.
- Two-person cover feels crowded: make one person the lead, put the second at shoulder height or side hero position, keep title behind/above faces.
