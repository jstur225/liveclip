# Style System

## Visual DNA

- Format: vertical 3:4 cover for Xiaohongshu/Rednote feed. Design for instant recognition on a phone.
- Energy: loud, crowded, comedic-dramatic, tutorial-oriented, high curiosity.
- Subject: one or two people dominate the frame. Faces are large, polished, expressive, and well lit.
- Depth: use forced perspective. Hands, props, trophies, books, laptops, flames, or app-icon tokens should feel close to the camera.
- Text: giant Chinese display lettering is a core visual object, not a caption.

## Composition Patterns

### One-Person Center Hero

- Main person centered from chest up or waist up.
- Face in upper-middle third, hands/prop in lower foreground.
- Top headline curves or spans full width behind/above head.
- Bottom subtitle or checklist locks the design.

Good for topics like AI tools, workflows, tutorials, reviews, "3 steps", "4 methods".

### Two-Person Hero Pair

- Two people fill the middle: lead on left or center, co-star on right.
- Make roles visually distinct: teacher/student, hero/rival, creator/character, modern/fantasy.
- Keep both faces large; do not let headline cover eyes or mouth.
- Use one shared action prop/effect to connect them.

Good for drama, character, imitation, duet, comparison, "AI短剧", "AI视频", "AI Agent".

### Object-in-Hand Tutorial

- Subject presents a book, trophy, laptop, icon tiles, signboard, or glowing object.
- Object contains or implies the topic.
- Use shallow depth, rim lighting, and exaggerated scale.

Good for "工具合集", "秘籍", "工作流", "教程", "Prompt".

## Typography

- Main title:
  - Use very heavy block display Chinese style.
  - Fill colors: orange `#ff5a00`, red `#ff1e13`, blue `#045cff`, white for secondary English.
  - Stroke: thick white outline, then dark shadow or grey extrusion.
  - Shape: slightly arced, skewed, perspective, or squeezed to fill the width.
  - Size: top title should nearly touch left/right edges.

- Subtitle:
  - Orange/red fill with white outline, or white fill with black outline.
  - Slight tilt is acceptable.
  - Keep to one short line unless bottom checklist is used.

- Checklist:
  - Green rounded check icon, white tick, black/white outlined label.
  - Labels should be short: 2-5 Chinese characters each.
  - Put in a black or transparent bottom band only when needed for contrast.

## Color And Lighting

- Use saturated cyan sky, deep blue stage, fire orange, strong red/orange headline, or electric blue headline.
- Avoid muted beige, flat grey, and minimal design.
- Add rim light behind heads and shoulders.
- Push local contrast around face, hands, title, and props.
- Use glow, sparks, smoke, lens flare, motion streaks, or explosion when it supports the topic.

## Scene Ideas By Topic

- AI tools / tool collection: conference hall, glowing desk, floating app tiles, hands presenting icon tokens.
- AI tutorial / prompt sharing: fast-food counter, classroom, desk, scroll, book, sign cards, "secret manual".
- AI video / TVC / short drama: film set, kitchen, stage, camera lights, clapboard, director props.
- AI agent / automation: futuristic dashboard, hologram, robot assistant, web pages, task cards.
- Ancient/fantasy style: blue sky with bamboo, wuxia costumes, scrolls, fire, sword, magical glow.
- Comparison/review: versus composition, two characters, split-color effects, trophy or ranking board.

## Prompt Fragments

Use these fragments inside generation prompts:

```text
viral Chinese Xiaohongshu tutorial cover, huge outlined Chinese headline, saturated colors, exaggerated foreground perspective, expressive face, cinematic rim light, sharp phone thumbnail readability
```

```text
top 30% reserved for giant blocky Chinese text with thick white stroke and dark drop shadow, face not covered, bottom checklist with green check icons
```

```text
hands reaching toward camera holding [object], [topic-specific scene], sparks and glow, dramatic wide-angle perspective, playful but premium creator cover
```

## QA Checklist

- Main title readable when viewed small.
- Face identity preserved from the uploaded portrait(s).
- Eyes, mouth, and key props are not blocked by text.
- Scene clearly matches the topic without needing explanation.
- Cover has at least three depth layers: background, person, foreground object/effect/text.
- No watermark, malformed face, extra fingers as focal point, or gibberish visible in primary text.
- Final image feels like a creator tutorial cover, not a clean ad poster or generic fantasy portrait.
