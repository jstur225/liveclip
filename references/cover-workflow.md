# Traceable short-video cover workflow

## 1. Required inputs

| Field | Requirement |
|---|---|
| Platform | Name the platform and confirm 9:16 unless the user requests another ratio |
| Source | Authorized video, frame, or portrait |
| Content evidence | Approved transcript, script, or exact spoken claim |
| Topic label | Usually two to four short words; four Chinese characters work well for BG-01 |
| Main hook | One concise promise, conflict, question, or conclusion |
| Supporting line | Optional context that prevents the hook from becoming misleading |
| Forbidden content | Names, logos, claims, private information, or visual changes that must not appear |
| Output state | Candidates only, approved PNG, or approved PNG plus first-frame packaging |

Do not begin generation while the exact Chinese strings are ambiguous.

### Template readiness and text contracts

| Template | Current state | Exact-title assembly | Local hard constraints |
|---|---|---|---|
| CP-01 | D1 approved; D2/D10 generalized | `leading + rear + connector + frontLines` | rear/front depth, pink `#E61B61`, fine grain only |
| BG-01 | API v2 structure/text pass, identity hard fail; hybrid composition pending | `topicGlyphs + hookLines + supportingLine` | API renders empty environment + rear glyphs only; local original-pixel subject and foreground hook |
| SH-01 | local original-pixel v5 approved 2026-08-26 | `heroLabel` plus exact-title `subtitleLines` | approved master `references/template-1/sh-01-approved-v1.png`; each subtitle line independently fills 86-94%; 5px subject contour; visible green accents |

CP-01/BG-01 assemblies and SH-01 `subtitleLines` must equal the Feishu title after its management prefix is removed. SH-01 alone permits an additional evidence-backed four-glyph `heroLabel`; it is a primary topic anchor, not an invented second claim. Template compatibility is a hard gate: do not force a title into BG-01 when it has no meaningful four-glyph topic field, and do not use SH-01 when no defensible four-character topic can be extracted.

## 2. Select real source frames

Sample three to five frames from different moments. A useful frame has:

- sharp eyes and recognizable facial features;
- a natural mouth shape rather than a mid-blink or extreme phoneme;
- an authentic gesture that is completely visible;
- separation between the head, hands, and frame edges;
- sufficient negative space for the chosen layout;
- no private attendee, sensitive slide, or unauthorized logo that would survive the edit.

Create a source contact sheet and retain the timestamps. If none of the frames is suitable, stop and ask for another portrait or a different section of video; do not synthesize a replacement identity.

## 3. Freeze the cover brief

~~~yaml
unit_id: DEMO-01
platform: vertical-short-video
canvas: 1080x1440
source_frame: sources/DEMO-01_source_02_12.8s.jpg
topic_label: 认知升级
main_hook: 越努力，越焦虑？
supporting_line: 先把目标拆成三步
identity_lock:
  - preserve face, age, hair, clothing, jewelry, and real gesture
forbidden:
  - extra words
  - logos or watermarks
  - body reshaping
  - claims absent from the video
status: candidate
~~~

## 4. Check the headline against the video

The main hook may compress the spoken idea but may not reverse or strengthen it.

Hard failures include:

- changing “my observation” into a universal fact;
- adding numbers, rankings, health effects, legal claims, or guarantees not supported by the video;
- removing a qualifier that changes the conclusion;
- using a reference image's headline because it looks more clickable;
- implying that a trend is currently hot without separate platform evidence.

When a strong hook needs context, keep the hook short and use the supporting line to restore the qualifier.

## 5. Build one unified candidate from original inputs

In production, use the first human-approved cover as the visual master and the authorized raw video frame as the sole identity source. During BG-01 calibration, a reference-only master is allowed but the result must remain `productionEligible=false` until a human approves one output as the new master. CP-01/BG-01 may use one unified redraw when required. SH-01 is different: its intentional purple sticker contour makes local original-pixel composition the production path, so the person must never be repainted. Never use a generated cover as the identity source for another generation.

For structural calibration only, the local layer order is:

1. background (local, or an optional API result containing no person and no text);
2. deterministic rear title;
3. original-pixel person cutout;
4. deterministic front title.

For CP-01/BG-01, the local compositor is primarily for masks, size, occlusion, and bounding-box calibration. For SH-01, the local compositor is the final renderer: it applies a deterministic cool-gray background, exact 5px purple subject contour, original-pixel subject, green textless accents, and local text. Each SH-01 subtitle line is measured independently to 86-94% of canvas width, so a short second line uses a larger font instead of inheriting the first line's size.

Production commands:

~~~powershell
.venv-cover/Scripts/python.exe -m pipeline.cover_agent prepare --plan cover-plan.json --out-dir covers/tasks
.venv-cover/Scripts/python.exe -m pipeline.cover --integrated-redraw --visual-master approved-master.png --identity-source raw-frame.jpg --prompt-file covers/tasks/d02-prompt.txt --output covers/tasks/d02-api-result.png
.venv-cover/Scripts/python.exe -m pipeline.cover_agent qa --tasks covers/tasks/cover-tasks.json
~~~

SH-01 local production candidate:

~~~powershell
.venv-cover/Scripts/python.exe -m pipeline.cover_compositor compose-sh01 --subject covers/d1-subject.png --output covers/d1-sh01.png --hero-label "管理忠告" --subtitle-lines "给不想做管理的创业者" "一个忠告" --text-width-ratio 0.92
~~~

The bundled BiRefNet model is the SH-01 identity-preserving extraction path and the local compositor is its default final renderer. For API-rendered templates, the current provider returns either exact 2160×2880 or an exact-3:4 1K result; normalize an approved 1K result to 1080×1440 without cropping.

## 6. Candidate review and human gate

Reject before scoring if any hard gate fails:

- face or body identity changed;
- approved headline words are misspelled, omitted, duplicated, or supplemented;
- the cover includes an invented watermark, logo, or promotional line;
- the hook overstates the video;
- important facial features or hands are cropped;
- text lies inside a platform UI risk zone.

For candidates that pass hard gates, compare:

| Dimension | Question |
|---|---|
| Thumbnail readability | Can the topic and hook be understood at 25 percent scale? |
| Subject clarity | Is the person immediately recognizable and visually dominant? |
| Content fit | Does the cover prepare viewers for the actual video? |
| Visual hierarchy | Is there one obvious reading order rather than several competing headlines? |
| Series consistency | Does it belong with the other approved covers without becoming identical? |

Original presentation screens, slides, venue labels, numbers, and readable source-scene text may remain. They are environmental evidence, not extra headline copy.

Present the single candidate and ask the human reviewer to approve it explicitly. Default cost policy is one request per item; file existence and successful technical QA are not approval.

## 7. Revise the selected version

If a hard gate fails, return to the approved visual master plus the original identity frame. Never use the failed generated candidate as image-to-image or identity input. A retry is allowed only for a concrete hard failure. Typical failures include:

- correct one character;
- move a title away from the face;
- increase hook contrast;
- reduce subject scale slightly;
- restore a clipped hand;
- remove an accidental decorative word.

If a character, color, size, line break, face, or hand is wrong, fix the task prompt and regenerate once from the original inputs. If the issue is preference rather than a hard failure, keep the current result and ask for human direction before spending another request.

## 8. Normalize and package

Normalize the approved image:

~~~bash
scripts/normalize_cover.sh approved.png approved_1080x1440.png
~~~

Only after explicit cover approval, optionally write it into frame zero:

~~~bash
scripts/embed_cover_first_frame.sh clean.mp4 approved_1080x1440.png packaged.mp4
~~~

The packaging script resets video PTS, overlays the cover only when frame number equals zero, re-encodes video, and stream-copies the source audio. It does not create a visible title-card pause.

If the user wants a cover visible for 0.5 to 2 seconds, treat that as a separate title-card request and confirm duration, transitions, and audio behavior first.

## 9. QA and handoff

~~~bash
scripts/verify_first_frame.sh clean.mp4 approved_1080x1440.png packaged.mp4 qc
~~~

The handoff should include:

~~~text
covers/
  sources/
  source_contact_sheet.jpg
  candidate.png
  approved_cover.png
packaged.mp4          # only if requested
qc/
  expected_cover.png
  frame_01.png
  frame_02.png
  frame_03.png
  source_frame_02.png
  first_three_contact_sheet.jpg
  report.txt
decision.md
~~~

Decision record:

~~~markdown
# Cover decision

- Source video:
- Source frame and timestamp:
- Exact topic label:
- Exact main hook:
- Exact supporting line:
- Candidate file:
- Approved version:
- Human approver:
- Packaging requested: yes/no
- Technical QA: pass/fail
- Publication approval: not included / separately confirmed
~~~
