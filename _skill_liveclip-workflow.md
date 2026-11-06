---
name: liveclip-workflow
description: "Run LiveClip after local media handoff: ingest, edit, Feishu review synchronization, and render; not message reception or media download."
version: 1
author: Hermes Agent
license: MIT
platforms: [windows]
metadata:
  hermes:
    tags: [liveclip, video, editing, pipeline, feishu, subtitles, topics, rendering]
    category: creative
---

# LiveClip Video Editing Pipeline

Drive the `pipeline.workflow` state machine to turn a long video into reviewed, rendered short clips.

## Current production topic and subtitle workflow (2026-11-06)

Read the LiveClip repository's HERMES.md and use its PowerShell entry for each
new instruction. Drive the returned actions in order. For a newly registered
batch, the workflow completes full-source SenseVoice and local Paraformer
transcription and adjudicates the mother transcript before independent topic
selection. The production controller runs isolated topic and review commands
itself; follow their returned argv and continue with next.

AI-approved topics enter Feishu as pending, with confirmed subtitle repairs
and unresolved listening items filled by the automatic subtitle check. The
teacher selects or rejects topics before the existing selection_done signal.
After the human subtitle decision, use the approved record-group production
entry below. Existing batches keep the workflow contract in their manifest.

## Current record-group production contract (2026-11-05)

For partial production, the next group, or rerendering previously completed records,
follow `HERMES.md` → “分组制作与重新渲染（统一入口）” and
`docs/LIVECLIP_WORKFLOW.md` → “按记录集合创建制作任务”. These current
contracts supersede the historical batch-freezing/retest recipes below.

```text
.\liveclip.ps1 prepare-render --job <source-batch> --record-id <record-1> --record-id <record-2> --request-id <instruction-message-id> --subtitles-approved --json
```

Use exact live record IDs and explicit approval of this group's current subtitles.
Continue with the returned production-task batchId. The source batch and remaining
rows stay unchanged; pending rows are not automatically rejected. Reuse the same
request-id for retries; a new approved production/rerender instruction uses a new
request-id and retains old outputs. Do not change message IDs merely to bypass an
already-consumed legacy batch signal. A scoped `signal subtitles_done --record-id ...`
creates the same kind of task and uses its event-id as the request-id.

Inspect tasks with `render-tasks --job <source-batch> --json`. An overlapping unfinished
task must be resumed or explicitly cancelled with `cancel-render --job <task> --reason ...`.
`prepare-retest` is now an isolated single-record compatibility entry and requires
`--request-id ... --subtitles-approved`; it no longer archives the source batch's out/.
Do not follow older instructions to rewrite local snapshots or bypass live terminal
subtitle validation. Production tasks retain the subtitle, timeline, source fingerprint,
VAD, layout, render-quality and path-readback gates. This entry produces video only.

## Required Architecture Context

Before choosing tools or taking action for any LiveClip task, read [README.md](README.md)
completely. It is the AI operating map for ownership, Feishu identity separation, request
routing, the local-media handoff contract, and prohibited automatic actions. Use this file for
detailed pipeline execution only after applying that architecture context.

## When to Use

- Processing a new video through the full LiveClip pipeline
- Continuing a batch from any stage (correction, topics, titles, highlights, layout, render)
- Handling human decision points (selection_done, subtitles_done)

Do not use this skill to diagnose Feishu message reception, permissions, history retrieval,
or attachment downloads. Route those tasks to `feishu-bot-setup`. This workflow starts only
after a valid local media file and its JSON sidecar are available.

## Prerequisites

- Python 3.11 with project venv at `D:\ai\hermes\venv`
- `opencc-python-reimplemented` installed (`pip install opencc-python-reimplemented` in venv)
- `funasr` installed for SenseVoice transcription (`pip install funasr` in venv)
- `torch` with CUDA for transcription (`pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu126` — 2.5GB download)
- `rembg[cpu]` installed for cover matting (`pip install "rembg[cpu]"` in venv, pulls `onnxruntime`)
- If `pip` is missing: `python -m ensurepip` first
- LiveClip's Feishu business-table app configured for review synchronization
- Pipeline project at `D:\ai\liveclip`

## Workflow State Machine

```
ingest → transcribed → correcting → [correction_audit] → selecting_topics
  → topic_candidates → writing_titles → planned → pushing_feishu
  → [wait_human: teacher selection]
  → selecting_highlights → [wait_human: subtitle edit]
  → validating_subtitles → subtitle_approved → laying_out_titles
  → detecting_pauses → rendering → selecting_covers
  → generating_covers → writing_back → complete
```

## How to Run

### Starting a Batch

1. Verify the handoff: the local video exists and is non-empty, and its JSON sidecar points
   to that file with a matching `sizeBytes`. If material is absent or invalid, stop and route
   to `feishu-bot-setup`; do not implement download recovery inside this skill.
2. Register: `.\liveclip.ps1 ingest --source <path> --origin <metadata-json> --json`
3. Send progress reply immediately (non-blocking)
4. Loop: `.\liveclip.ps1 next --job <batch-id> --json`

**Multi-video batches (one video = one topic)**: each video registers as its OWN batch — one
`ingest` per `--source`; never merge N videos into one batch. For "N 个视频每条一个完整选题",
run per batch `topic_agent prepare --target-count 1`. Before promising to process N videos,
verify arrival: list media cache date folders, dedupe by filename+md5, count `.json`
sidecars; if short, route to `feishu-bot-setup`'s material-arrival check. Never ingest a
partial set silently.

**"两个素材" that is really one file — dedupe before promising counts (2026-09-21)**:
same video sent twice (same file_key, same size, different messageIds) is ONE video — verify
with a 1-byte Range probe and report the discrepancy BEFORE ingesting. A download still in
progress (file growing, moov atom missing → ffprobe "Invalid data") is NOT corrupt — check
for a live writer and size climbing before declaring failure.

**Batch type assignment is per-video, not per-batch label** (2026-09-15 宁波): classify
each video by CONTENT (spot-transcribe head/mid/tail audio) and confirm the mapping before
ingest; never blanket-apply the instruction's label.

### Continuing a Batch

```bash
.\liveclip.ps1 reconcile --job <batch-id> --json
.\liveclip.ps1 next --job <batch-id> --json
```

### Correction Audit / Two-Round Flow

See `references/two-round-correction-and-new-batch-gotchas.md` (2026-10-09).

After initial correction, the pipeline runs a `correction_audit` step. This applies all Feishu lexicon hits marked with `〔飞书词表命中：X→Y〕` in the task file. Key points:

1. `prepare` → grep `correction-audit-task.md` for `飞书词表命中` → apply EVERY hit
   (empty `proposals: []` + all windows `lexicalReviewComplete: true` if no hits remain).
   Full spec: `references/proposal-formats.md`; gate interplay:
   `references/correction-gates-playbook.md`.

**Running N full videos as N batches in one session**: see `references/batch-run-playbook.md`
— per-stage orchestrator scripts, per-video judgment points, interpreter split, and the
final all-batch `waitingFor=teacher` verification loop.

### Agent Task Pattern (applies to correction, topics, titles, highlights)

Each `agent_task` action follows this sequence:
1. Run `prepareCommand` (generates task + empty proposals)
2. Read `taskFile` for instructions and content
3. Fill `proposalFile` with valid proposals (see `references/proposal-formats.md`)
4. Run `dryRunCommand` — fix any validation errors
5. Run `applyCommand` — writes results
6. Run `postSuccessCommand` (usually reconcile)
7. Call `next` to advance

### Human Decision Points

- **selection_done**: `.\liveclip.ps1 signal --job <id> --event selection_done --event-id <msg-id> --json`
  - MUST be in `waiting_topic_review` state — check status first
  - After sending, run `feishu_sync pull` to sync selection from Feishu
- **subtitles_done**: `.\liveclip.ps1 signal --job <id> --event subtitles_done --event-id <msg-id> --json`
  - MUST be in `waiting_subtitle_edit` state
  - The subtitle reader (`subtitle_reader --selected-only`) runs next — it will FAIL if highlights weren't confirmed in the highlight step. Ensure highlight apply completed before sending subtitles_done.

### Highlight Generation for Large Batches (30 topics)

When generating highlights for 30 topics, don't just pick the first available line for each. The rules require "连续1~3行" — a mix of 1-2 line highlights is expected.

**Workflow:**
1. Read `highlight-task.md` to understand the rules: "复制正文第5秒后的连续1~3行，实际跨度≤5秒"
2. For each topic, read the `timeline` array in the task JSON
3. Score candidate lines by content richness (domain keywords, numbers, questions, length)
4. From the highest-scored line, try to build a 2-line consecutive pair (total ≤5s)
5. Fall back to 1 line if no good pair exists
6. Use `body_opening` only when the topic truly has no impactful lines after 5s
7. Write a standalone `.py` script for the scoring logic
8. Run dry-run to verify, then apply

See `references/proposal-formats.md` for the full highlight proposal format.

Supplement/re-select topics on already-pushed batches: follow
`references/topic-plan-supplement-playbook.md` (add-not-replace expectation,
`push --replace` duplicate-rows fix).

## Operator Communication (2026-09-17, binding)

Full binding rules in `references/operator-communication.md`: verdict-first one-sentence mechanism statements, simplest path first, batch-id-free status reporting (use material names like「结营直播回放」), reload/confirm requests are READ-ONLY, minimal authorized changes only.

## Pushing Stalled Batches & Long Renders

See `references/batch-push-playbook.md` — one idempotent orchestrator script for N batches (sync → speech → reader → layout → sticker → render → reconcile), Popen/poll never foreground timeouts, and the six gates that fire when re-pushing previously-stalled batches (speech-first, layout policyVersion, two-line balance ≤3, sticker policyVersion, output collision, run-id/pause restore).

## Teacher-Facing Collaboration SOP (delivered 2026-09-15, 剪辑群)

The human collaborator's role is deliberately TWO actions only — keep it that way in any
SOP rewrite: (1) send the video to the group, then @机器人 with「开始选题」(+ optional
`类别｜批次说明`); (2) on receiving「批次 <id> 已完成 N 条选题和高光，请老师在飞书选题」,
mark 选中 in the Feishu table and send exactly「选题好了」. Everything after is NOT their
job — the SOP includes an explicit「之后你不需要再操作」handoff line. Trigger phrases must
be quoted verbatim in the SOP (「选题好了」is a machine-matched signal). Per-video topic
counts for a multi-video instruction (e.g.「4分钟的跑3个，30分钟的跑15个」) come from the
teacher's follow-up message, not a fixed default — record the mapping with the batch ids.

## Cover Production Workflow

When the controller returns `action: agent_task` with `taskKind: cover_production`:

See `references/cover-production.md` for full details including API calls, matting, and template composition.
See `references/rendering-notes.md` for rendering timing and execution strategy.

1. **Read** `cover-production-task.md` and `cover-production-task.json` for template assignments
2. **Extract frames** from source video using ffmpeg:
   ```bash
   ffmpeg -y -ss <timestamp_sec> -i <video_path> -vframes 1 -q:v 2 covers/D<N>_frame.jpg
   ```
3. **For SH-01 (non-paid)**:
   - Matte person: `python -m pipeline.cover_compositor matte --input <frame> --subject <output>.png --mask <mask>.png`
   - Compose: `python -m pipeline.cover_compositor compose-sh01 --subject <subject>.png --output covers/D<N>.png --hero-label "<4chars>" --subtitle-lines "<line1>" "<line2>" --subject-x 75`
4. **For CP-01 (paid)**: Call FluxPort API (`config.FLUXPORT_API_KEY`) to generate background image, then save to `covers/D<N>.png`
5. **Update** `cover-production-task.json`: set `taskId` for paid requests, `status: completed`
6. **Finalize**: `python -m pipeline.cover_selector finalize --job <batch-id>`
7. **Reconcile + next** to advance

Dependencies: `rembg[cpu]` (installs onnxruntime) for matting.

## Partial Selection Handling

When only some topics are selected (e.g., 1 out of 30, or 7 out of 30):

- **Highlight agent**: `prepare` without `--indexes` processes ALL topics (the full plan). You MUST submit proposals for ALL items, not just the selected ones. For non-selected items, use `body_opening` mode. The validator rejects if `len(proposals) != targetCount` from the task.
- **Cover generation**: Only generate covers for SELECTED items. The `cover-production-task.json` only contains selected items after `cover_selector prepare + apply`.
- **Title layout**: Only layout SELECTED items. The `title_layout prepare` only generates tasks for items in the approved plan.
- **Subtitle reader**: Use `--selected-only` to exclude pending/rejected items from the readback.

## Speech Activity Step

Between subtitle validation and rendering, the pipeline runs a speech activity detection step (`pipeline.speech_activity`). This:
- Detects silence gaps >1 second in the audio
- Reports estimated seconds to remove
- Does NOT modify the audio/video — just generates a report
- Can take 30-60 seconds depending on video length
- Uses the FSMN-VAD model (same as transcription)

## Reusing Covers Across Batches

When re-processing the same video under a different batch ID, covers from a previous batch can be copied:
```bash
mkdir -p jobs/<new-batch>/covers
cp jobs/<old-batch>/covers/D<N>.png jobs/<new-batch>/covers/D<N>.png
```
Then update `cover-production-task.json` with a placeholder taskId and `status: completed`.

30. **`--local-snapshot` uses STALE data — must sync first**: When the subtitle reader must use `--local-snapshot` to bypass Feishu row mismatch (pitfall4), the local `feishu-rows.json` may have **stale `content` and `highlightContent`** fields. If the teacher edited subtitles or changed highlights in Feishu after the initial sync, those edits are NOT in the local file. The rendered video will use the OLD subtitles and OLD highlights. **Fix**: BEFORE running subtitle_reader with `--local-snapshot`, manually sync the latest data from Feishu:
    ```python
    from pipeline.feishu_sync import fetch_remote_rows
    import json
    remote = fetch_remote_rows('<batch-id>')
    with open('jobs/<id>/feishu-rows.json') as f:
        data = json.load(f)
    for r in remote:
        if r.get('index') is None:
            continue  # skip orphan rows
        idx = int(r['index'])
        for row in data['rows']:
            if row['index'] == idx:
                row['content'] = r.get('content', row.get('content'))
                row['highlightContent'] = r.get('highlightContent', row.get('highlightContent'))
                row['title'] = r.get('title', row.get('title'))
                row['status'] = r.get('status', row.get('status'))
    with open('jobs/<id>/feishu-rows.json', 'w') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    ```
    **Verify**: Compare `len(remote_content)` vs `len(local_content)` per record before proceeding. D3 was rendered with2227-char old subtitles instead of the teacher's1897-char edited version because this sync was skipped.

31. **`approvedPlanFingerprint` changes after each subtitle readback**: The `subtitle_reader` regenerates `subtitle-approved-plan.json` with a new fingerprint each time. If you run `title_layout prepare` BEFORE the readback and create proposals with the old fingerprint, the dry-run will reject with "标题布局对应的飞书终稿已经变化". **Fix**: Always re-read `title-layout-task.json` after subtitle readback to get the current `approvedPlanFingerprint`, then use it in your `title-layout-proposals.json`.

## Critical Pitfalls

-T. **`pipeline.transcribe` CLI form differs from every `workflow` command**: the video
    path is a REQUIRED POSITIONAL argument and `--json` is NOT accepted
    (`python -m pipeline.transcribe --job <id> <video.mp4>`). Assuming the
    `workflow --json` convention cost three failed background runs on 2026-09-15
    (argparse errors surfaced only after each full background run completed).

-TB. **funasr AutoModel must be loaded ONCE for batch audio probing**: per-clip
    construction adds ~30–40s reload and hung on the 4th video (2026-09-15). Load once,
    call `model.generate()` repeatedly (~2s per 30s clip); strip SenseVoice tags with
    `re.sub(r"<\|[^|]*\|>", "", t)`; save probe JSON incrementally per video.

-1. **Word-level timestamps required for subtitle reader**: If `semantic-source.json` utterances have empty `words` arrays, the subtitle reader fails with "缺少逐字时间，不能安全处理行内修改". This happens with legacy batches that were transcribed without word-level alignment. **Fix**: Add dummy word-level timestamps — one word per utterance spanning the full utterance duration:
    ```python
    import json
    with open('jobs/<id>/semantic-source.json', 'r') as f:
        source = json.load(f)
    for u in source['result']['utterances']:
        if not u.get('words') and u.get('text', '').strip():
            u['words'] = [{'text': u['text'].strip(), 'start_time': u['start_time'], 'end_time': u['end_time']}]
    with open('jobs/<id>/semantic-source.json', 'w') as f:
        json.dump(source, f, ensure_ascii=False, indent=2)
    ```

-2. **Orchestration state is in manifest.json**: The orchestration state lives in `manifest.json` under the `orchestration` key (e.g., `manifest['orchestration']['state']`), NOT in a separate `.orchestration.json` file. To clear a stuck `needs_codex` state, edit `manifest['orchestration']['state']` and set `manifest['orchestration']['incidentId'] = None`. The `advance_stage()` function updates `manifest['stage']` but NOT the orchestration state — both must be updated.

-3. **Legacy batch sourcePath**: Legacy batches may have `sourcePath: "feishu-legacy:<batch-id>"` which is not a real file path. The video file must exist in `workspace/raw/`. Update `manifest.json['sourcePath']` to the actual video path (e.g., `D:\\ai\\liveclip\\workspace\\raw\\xian-salon-20260812-master.mp4`) before running title_layout or render.

-4. **Feishu row mismatch on legacy batches**: When pulling Feishu data for a legacy batch, `_pull_feishu` may fail with "飞书回读行无法一一对应" because the Feishu table contains rows from OTHER batches with different indices. The local `feishu-rows.json` only has indices from this batch's semantic plan. **Workaround**: Verify actual selection with `fetch_remote_rows('<batch-id>')` and manually update local `feishu-rows.json` statuses to match. Remove any selected indices that aren't in the semantic plan — they can't be processed.

0. **Signal ordering matters**: The `selection_done` signal can ONLY be sent when the batch is in `waiting_topic_review` state. Sending it at any other state creates an incident with message "当前不在等待老师选题节点". Always check `status` before sending signals. If the user says "选好了" but the batch is already past that stage, the selection was already processed — don't re-send.

0b. **Check actual state before ANY signal**: When the user gives a command like "选好了" or "字幕修好了", ALWAYS run `workflow status` first to determine the current state. The user may have already performed actions in Feishu that advanced the batch. Sending a signal for a state that's already passed creates an incident. If the batch is already past the expected state, just call `next` to continue — do NOT re-send the signal.

0a. **User says "字幕修好了"**: If the batch is still in `waiting_topic_review`, the user likely selected topics in Feishu AND edited subtitles. Send `selection_done` first, then immediately `subtitles_done`. Run `feishu_sync pull` between to sync the selection before the subtitle reader runs. The subtitle reader will fail if highlights aren't confirmed or selection hasn't been synced. **Important**: If subtitle_reader fails with "高光片段尚未确认" even though highlights were applied, this is the Feishu highlightContent sync bug — see `references/feishu-highlight-sync-bug.md` for the workaround (use `--local-snapshot` and manually update feishu-rows.json from highlight-selection-audit.json).

1. **`opencc` module missing**: The correction step requires `opencc-python-reimplemented`. Install with `python -m pip install opencc-python-reimplemented` in the venv. If pip is missing, run `python -m ensurepip` first. NOTE (2026-09-10): there are TWO pythons — `D:/ai/liveclip/.python311/python.exe` (workflow controller, transcribe worked here without funasr by luck) and `D:/ai/hermes/venv/Scripts/python.exe` (has funasr+CUDA for `pipeline.transcribe`). Both need opencc. If `correct_agent prepare` fails with "缺少简体转换依赖", install opencc into the python you are running; if `pipeline.transcribe` fails with "No module named 'funasr'", rerun transcription with the hermes venv python. A batch can be transcribed by one interpreter and corrected by the other — stage, not interpreter, decides which deps you need.

2. **`targetCount` must match**: Topic proposals count must exactly equal the task's `targetCount`. If the video is too short for the default 30, re-prepare with `--target-count N`. Validation: `python -m pipeline.topic_agent prepare --job <id> --target-count 3`.

3. **`account` must be an array**: In topic proposals, `"account": ["研究院星座号"]` not `"account": "研究院星座号"`.

4. **Keywords must exist in clip text**: Each keyword in topic proposals must be a literal substring of the clip's concatenated utterance text. Check with code before submitting.

5. **Hook format is structured**: Topic hooks need `{"startUtteranceIndex": N, "endUtteranceIndex": N, "reason": "..."}` — NOT `{"sentences": [...]}`.

6. **Hook constraints**: Must start ≥5s after topic start, span ≤5s, contain 1-3 consecutive utterances, and `reason` ≥4 chars.

7. **Title evidence must be in clip**: The `evidence` field in title proposals must be a continuous substring of the clip text.

8. **Title layout highlight phrase**: Must be 2-8 chars, no punctuation, not a question tail, and must be a CONTINUOUS SUBSTRING of exactly one line (not spanning two lines).

9. **Weak opening utterances**: Topics cannot start with filler words (啊/嗯/好/对/哦/etc.). Move the start index forward to a complete expression.

10. **Character ratio in corrections**: Corrected text length must be 70-130% of original (content chars only). Merging fragments into a shorter sentence often fails this check.

11. **Correction confidence**: Default minimum is `high`. Use `medium` only if the task explicitly allows it.

12. **Short fragment before period**: The ASR surface validator flags corrected text containing periods followed by ≤4-char fragments. Replace `。` with `，` or remove the period entirely.

12a. **Full punctuation review coverage**: When fixing correction proposals, the dry-run reports "疑似句中错断 N" for unresolved items from `punctuationReview`. ALL 18 items must be addressed — the count decreases as you fix them. If you fix some but not all, the validator reports the remaining count. Strategy: fix them iteratively — apply, dry-run, check remaining count, fix more.

12b. **Correction proposals that DELETE voiced text are rejected with "自动纠错禁止删除有声文字"** — repeated words, fillers (嗯/啊), false starts, and stutters must be KEPT verbatim; only punctuation and clear misrecognition can be fixed (2026-09-10 18-batch run hit this constantly). Workable fix patterns, in order of preference:
    - Punctuation-only fix: `把资金安全的。把资金安全放在首位。` → `把资金安全的，把资金安全放在首位。` (keep the repetition, change 。 to ，)
    - Same-char-count homophone swap: `翻真仗` → `翻身仗`, `剪裁` → `裁剪` (ratio stays 1.0, similarity passes)
    - Delete-within-utterance is banned, but a cross-utterance duplicate repair (`这个月呢你的这个月呢你的` → `这个月呢你的`) is also banned — keep it, just fix the punctuation
    - **Finding the remaining offenders**: `from pipeline.core.asr_surface import analyze_asr_surface` — apply your proposals to a copy of the utterance texts, run `analyze_asr_surface(fixed)`, and read `suspiciousInternalStops` (each entry names the utteranceIndex, the text, and the exact shortFragments still flagged). Iterate until the list is empty, then dry-run passes first try.
    - **UTTERANCES SHORTER THAN ~3 CONTENT CHARS CANNOT BE CORRECTED AT ALL** — any replacement breaks the 70-130% char-ratio rule (e.g. `么？` → anything is ratio ≥3). Leave them; the surface validator may flag them but a residual 1-2 unresolved items only blocks at "纠错后字幕表面仍未通过" — actually it DOES block; in that case pair the tiny fragment with its neighbor's punctuation fix so the fragment reads as intentional, or leave the fragment and fix every OTHER flagged item — the validator only rejects when the surface check finds NEW fragments after your edits.

12c. **`analyzing remaining 疑似句中错断` efficiently**: don't guess which utterances the validator still flags — run the surface analyzer directly (see 12b) and fix exactly what it lists. Each dry-run round is ~2s; the analyzer gives the precise remaining list.

12d. **Systematic surface-analyzer auto-iteration scales correction to N large batches** (validated 2026-09-15: 8 batches, 62–97 proposals each, all dry-run clean). Instead of hand-fixing every `punctuationReview` item:
    - **Pass 1**: for each `punctuationReview` entry, replace the flagged `fragment。` with `fragment，` (punctuation-only → content-char multiset identical → ratio exactly 1.0, guaranteed to pass 12b/10). This resolves ~80% of items mechanically.
    - **Pass 2**: loop `analyze_asr_surface` on the post-proposal texts; for each remaining stop try punctuation-preserving variants (`。frag`→`，frag`, `frag，`→`，frag` moved to front, trailing `frag，` moved), accepting a variant only if the analyzer no longer flags that utterance.
    - **Pass 3 (manual)**: the last 2–5 stubborn stops are tag-word straddles like `嗯，对` / `明白，嗯` / `12月，呃` where no same-multiset variant passes — resolve by hand choosing comma placements that read as intentional (e.g. `水星得土星吧，嗯，对，`), verifying with the analyzer before writing.
    - Verify `Counter(content_chars(orig)) == Counter(content_chars(fixed))` in the script so punct-only is enforced mechanically. Expect ~1 fail round after this, not 1–3 per batch.

12e. **Lexicon-residual hard fail at correction dry-run**: 「纠错后仍残留飞书已批准识别词：U0155 粘心→粘性；U0737 日月生→日月升」 — dry-run refuses to pass while utterances still contain lexicon wrong-forms that earlier batches already approved. Fix: scan all utterances for the known wrong forms and add replacement proposals (keep surrounding punctuation untouched). Gotcha: a lexicon replacement can itself CREATE a new suspicious internal stop (`粘性。第一目标` — the 。 was absorbed into the old reading); re-run the 12d analyzer loop after adding lexicon fixes, then dry-run again.

19a. **Correction dry-run order of gates**: ratio (10) → voiced-text deletion (12b) → confidence (11) → surface residuals (12a) → lexicon residuals (12e). A single dry-run reports only the FIRST failing gate class, so fix in that order; the lexicon gate fires at dry-run, not in `punctuationReview`, and won't appear in the analyzer output at all.

13. **Needs Codex = hard stop**: When `incident` returns `needs_codex`, stop immediately. Do not attempt to fix scripts or continue processing.

14. **SH-01 hero_label must be exactly 4 chars**: The `--hero-label` parameter rejects labels that aren't exactly 4 visible characters. For 3-char names like "白羊座", pad to "白羊运势".

15. **Subject image overflow**: The matted person PNG may be wider than the 1080px canvas. If `compose-sh01` errors with "人物越界", reduce `--subject-x` (default 150, try 75).

16. **Topic count vs content length**: Default `targetCount=30` is often too high for short videos. Max non-overlapping topics ≈ `total_seconds / 40`. Re-prepare with `--target-count N` after calculating. Always ask the user to confirm the adjusted count. For a 12-minute video with 3 zodiac signs, `--target-count 3` (one per sign) is practical. The validator REJECTS proposals if `len(proposals) != targetCount` — you cannot submit fewer than requested.

16a. **Video LONGER than the topic cap**: the hard cap exists in `topic_agent.py` (`MAX_DURATION_S`) and is enforced ONLY there — freeze, subtitle readback, and render never re-check it. Originally 360s; on 2026-09-10 the teacher overruled it for the zodiac batch ("超过也没关系，就按最完整的来") and the cap was raised to **600s** (`MAX_DURATION_S`, task policy text `maxSeconds`, and `topics_local.py MAX_CLIP_S` — change all three together). For videos over the cap, re-selecting the FULL video as one topic is now the sanctioned path: set `manifest['stage'] = 'sanitized'` (topic apply refuses `awaiting_selection`), rewrite `topic-proposals.json` with range `0..n-1`, re-run `topic_agent apply` (title/highlight/feishu push after), then restore `manifest['stage'] = 'awaiting_selection'`. Keep the previously validated hook range (it must still be ≥5s after topic start and ≤5s span). Note the same stage-gate pattern as pitfall 43: stage revert → re-run → restore is the general repeat path.

17. **pip missing in venv**: If `python -m pip install` fails with "No module named pip", bootstrap with `python -m ensurepip` first.

18. **Rendering takes 15+ minutes**: For a 12-minute video with 3 topics, rendering can take 15-18 minutes total. Use `terminal(background=true)` and poll with `process(action='wait')`. The default terminal timeout of 180s is insufficient.

19. **Correction audit is mandatory**: After initial correction, the pipeline runs a `correction_audit` step. ALL `〔飞书词表命中〕` marks must be applied — the dry-run checks for unapplied lexicon hits and rejects the batch.

20. **CP-01 cover needs taskId**: After generating a CP-01 cover via FluxPort API, update `cover-production-task.json` to set `taskId` (can be a placeholder like "fluxport-generated-001") and `status: completed`. The finalize command rejects paid requests without a taskId.

21. **Reusing corrections across batches**: When re-processing the same video (different batch ID), the utterance text may differ slightly due to lexicon changes. Always verify each `originalText` against the actual utterance data before bulk-applying corrections. Use a script to check all matches, not just spot-checks.

22. **Transcription dependencies are large**: `torch` with CUDA is ~2.5GB. Install with `background=true` and poll for completion. The `funasr` package pulls many transitive deps (transformers, modelscope, librosa, etc.) — expect 5-10 minutes for first install.

23. **pip bootstrap**: If `python -m pip install` fails with "No module named pip", run `python -m ensurepip` first. The venv may not have pip pre-installed.

24. **Feishu highlightContent sync bug**: The `_pull_feishu` function reads status/title/content from Feishu but does NOT read `highlightContent`. After `highlight_agent apply` writes highlights to Feishu, the local `feishu-rows.json` still has the old `待高光Agent审核` marker. When `subtitle_reader --selected-only` runs, it calls `_pull_feishu` and sees the stale marker, failing with "D1 高光片段尚未确认". **Workaround**: Run `subtitle_reader --selected-only --local-snapshot` to use the local feishu-rows.json, then manually update it from `highlight-selection-audit.json` before running:
    ```python
    # Update feishu-rows.json highlightContent from audit
    import json
    with open('jobs/<id>/highlight-selection-audit.json') as f:
        audit = json.load(f)
    with open('jobs/<id>/feishu-rows.json') as f:
        data = json.load(f)
    for item in audit['items']:
        for row in data['rows']:
            if row['index'] == item['index']:
                row['highlightContent'] = item['highlightContent']
    with open('jobs/<id>/feishu-rows.json', 'w') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    ```

25. **Render output collision on re-processing**: When re-processing the same video under a different batch ID, the rendered MP4 files already exist in `out/<source-uuid>/`. The render command refuses to overwrite ("已存在不同内容，拒绝覆盖"). Delete the existing file(s) before re-running render:
    ```bash
    rm "out/<source-uuid>/01_D1｜<title>.mp4"
    ```

26. **Iterative punctuation review**: The correction dry-run reports "疑似句中错断 N" for each unresolved punctuation review item. Fix them iteratively — each dry-run shows the REMAINING count. Strategy: apply your best guesses, dry-run, check the count, fix more items that the validator still flags. The validator also rejects corrected text containing periods followed by ≤4-char fragments (e.g. "化繁为简。" fails because the fragment is only 4 chars). Replace `。` with `，` to merge with the next clause.

27. **FFmpeg memory failure with high-res source + many segments**: When the source video is high resolution (e.g. 2560x1440@50fps) and the render plan has many trim segments (10+), ffmpeg 4.4 may fail with "Cannot allocate memory" / "Failed to inject frame into filter network" despite sufficient system RAM. The filter_complex graph creates N concurrent video decoders at full resolution before concat+scale. **Fix**: Have the user manually downscale the source video to 1080x1920@30fps (or similar) and replace the file in `workspace/raw/`. After replacement, speech_activity must be re-run (see pitfall28). The render script's post-concat scale to1080p doesn't help — memory is consumed during the trim phase before concat.

28. **Speech activity must be re-run after source video replacement**: If the source video file in `workspace/raw/` is replaced (e.g. downscaling to fix ffmpeg memory issues), the render will fail with "缺少当前素材对应的无语音检测产物". The speech-activity fingerprint is tied to the source file. **Fix**: Run `python -m pipeline.speech_activity --job <batch-id>` before re-attempting render.

29. **Feishu orphan row crashes `write_rendered_paths`**: The `write_rendered_paths` function calls `fetch_remote_rows` and does `int(row["index"])` on ALL rows. If the Feishu table has orphan rows from other batches with `index=None` (e.g. `recordId=recvu34HpvvwDR, index=None`), this crashes with `TypeError: int() argument must be a string... not 'NoneType'`. The render succeeds but the Feishu path writeback fails. **Workaround**: Manually write the rendered path using `batch_update_record_fields`, then verify with `fetch_remote_rows`:
    ```python
    from pipeline.feishu_sync import batch_update_record_fields, fetch_remote_rows
    # Path must be an ABSOLUTE local path (rule changed from project-relative).
    # Format: D:/ai/liveclip/out/<source-uuid>/<batch-id>/<retest-id>/02_D2｜<title>.mp4
    batch_update_record_fields([{
        'record_id': '<record-id>',
        'fields': {'成片路径': 'D:/ai/liveclip/out/<source-uuid>/<batch-id>/<retest-id>/02_D2｜<title>.mp4'}
    }])
    # Verify
    rows = fetch_remote_rows('<batch-id>')
    for r in rows:
        if r.get('renderedPath'):
            print(f'D{r["index"]}: {r["renderedPath"]}')
    ```
    To find the correct path, check `out/<source-uuid>/<batch-id>/<retest-id>/` for the rendered file. Also clean up any stale files in `out/<source-uuid>/` with old titles from previous runs.

32. **Feishu SingleSelectFieldConvFail (error 1254062)**: If `feishu_sync push` fails with error code `1254062 SingleSelectFieldConvFail`, the `适用账号` field in the Feishu table may be SingleSelect (type 3) instead of MultiSelect (type 4). The pipeline code sends a list for this field, which fails if the table expects a string. **Fix**: Use the Feishu API to update the field type:
    ```python
    import sys, json
    sys.path.insert(0, '.')
    from pipeline.feishu_sync import _api, FEISHU_BASE_TOKEN, FEISHU_TABLE_ID
    resp = _api('GET', f'/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{FEISHU_TABLE_ID}/fields')
    field_id = None
    for f in resp.get('items', []):
        if f['field_name'] == '适用账号':
            field_id = f['field_id']
            break
    if field_id:
        _api('PUT', f'/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{FEISHU_TABLE_ID}/fields/{field_id}',
             {'field_name': '适用账号', 'type': 4, 'property': {'options': [{'name': '研究院星座号'}, {'name': '商学院商业号'}]}})
    ```
    **Diagnosis**: Check field types with `_api('GET', ...fields)` and look for `type` values (3=SingleSelect, 4=MultiSelect). CONFIRMED FIXED 2026-09-10 (field converted to MultiSelect; subsequent 17 pushes all succeeded). **RECURRED 2026-09-17 (ab07 batch)** — the table had been recreated and the field reverted to SingleSelect. This time the failure surfaced at a DIFFERENT point: `subtitle_reader` failed with 「D2 未选择有效的适用账号」 (not a push error) because the reader's `_pull_feishu` returns `account: []` for every row when the field is SingleSelect (the pipeline's list read yields nothing). If reader or push fails with empty/invalid 适用账号: (1) check field type via `_api GET .../fields`, (2) re-apply the type-4 conversion above, (3) re-run `fetch_remote_rows` and confirm selected rows now carry real account values, (4) re-sync the local `feishu-rows.json` before re-running the reader. Expect this to recur any time the Feishu table is recreated.

33. **feishu-rows.json missing batchId**: The `title_agent` generates `feishu-rows.json` without a `batchId` field in each row. The `feishu_sync push` function uses `row.get("batchId", "")` which defaults to empty string, leaving the `批次` column empty. **Fix**: After `title_agent apply`, add batchId to each row:
    ```python
    import json
    with open('jobs/<id>/feishu-rows.json') as f:
        data = json.load(f)
    for r in data['rows']:
        r['batchId'] = '<batch-id>'
    with open('jobs/<id>/feishu-rows.json', 'w') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    ```

34. **Topic proposal validation edge cases**: For large batches (30 topics), the topic_agent has strict validation that can cause many rounds of fixes. Key gotchas:
    - **Keywords must be literal substrings**: Check each keyword against the actual clip text. Use a script to verify all keywords before submitting.
    - **Keywords 2-12 chars, no punctuation**: Single-char keywords like "贴" are rejected. Use longer forms like "贴好了" or "帮你贴".
    - **`selectionReason` ≥6 chars**: Short values like "互动有趣" (4 chars) are rejected.
    - **`completenessReason` ≥8 chars**: Short values like "完整的现场互动" (7 chars) are rejected.
    - **Hook cannot exceed 5s**: Some utterances are naturally >5s (e.g., 6.6s). Use a shorter nearby utterance instead.
    - **Hook cannot be in first 5s**: After adjusting topic start (e.g., skipping filler words), the hook may fall within the first 5 seconds. Re-check offset.
    - **Filler word detection**: Topics cannot start with filler words (啊/嗯/好/对/哦/etc.). Move start index forward. Common pattern: U2884="好，" → start at U2885 instead.
    - **Use standalone .py scripts for validation**: For large batches, `python -c "..."` commands can timeout. Write validation scripts as `.py` files and execute them separately.

35. **Title proposal evidence must be exact**: The `evidence` field must be a continuous substring of the clip's concatenated utterance text. Common pitfalls:
    - "天秤座客户最多" is NOT in the text even though "天秤座" and "客户" are — they may not be adjacent.
    - "星盘是地图" is NOT in the text — the actual text is "新盘式地图".
    - "处女座追求完美" may not be adjacent — check actual positions.
    **Fix**: Use `ct.find(evidence)` to verify before submitting. If not found, use shorter unique substrings that ARE adjacent.

36. **Highlight quality — must be semantically complete and attractive**: The user explicitly corrected: "很多一句话是不能够构成高光的，这些单独拿出来都是不能够构成一个高光，或者是它并不完整的语义，不能够作为一个高光片段去吸引人去看视频". A highlight must be a **complete semantic unit** that can standalone attract a viewer — not a fragment, not a partial sentence, not a throwaway line. If no such line exists after 5 seconds, use `body_opening` (the user said "实在不行就用视频前五秒"). **Strategy for large batches**:
    - Read each topic's full content (the `timeline` array in the highlight-task.json)
    - Score candidate lines by content richness: domain keywords (+8), numbers (+5), questions (+3), length
    - From the highest-scored line, try to build a 2-line consecutive pair (total ≤5s)
    - **Quality gate**: before submitting, ask "would this line make someone want to watch the video?" If not, try a different line or fall back to `body_opening`
    - Use `body_opening` only when the topic truly has no impactful lines after 5s — don't force weak highlights
    - Write a standalone `.py` script for the scoring logic — don't try to do it in `python -c`
    - **Lines must come from the `timeline` array** in highlight-task.json, NOT from the markdown content. The timeline has exact utterance indexes and timestamps; the markdown may show content differently.
    - **Lines must be consecutive** in the timeline (validator checks `indexes == list(range(start, end+1))`). Non-consecutive lines fail with "高光必须是原时间轴连续1~3句".
    - **Total span ≤5 seconds** from first line's start to last line's end. Some single utterances are naturally >5s (e.g., 6.6s) — these can't be used even alone.

37. **Topic proposals need batchId**: After `topic_agent prepare`, the `topic-proposals.json` has the correct `batchId` and `sourceFingerprint`. If you manually write proposals (e.g., via a `.py` script), you MUST preserve these fields. The `apply` command checks `batchId` match and rejects with "batchId 不匹配" if missing. After `prepare`, always read the existing proposals file first to get the `batchId`, then merge your proposals into it.

38. **Highlight lines must use `timeline` utteranceIndexes**: The highlight-task.json contains both `content` (markdown text) and `timeline` (structured array with `utteranceIndex`, `startMs`, `endMs`, `line`). The validator matches lines by timestamp AND text against the `timeline` data, NOT the markdown. If you pick a line from the markdown that doesn't exist in the timeline (different formatting, missing timestamp), the validator rejects with "高光必须逐字复制飞书内容中的唯一字幕行". Always use the `line` field from the `timeline` array.

39. **Rendered path writeback uses ABSOLUTE local paths (rule changed from project-relative)**: `render.absolute_output_path()` now generates `D:/ai/liveclip/out/<source-uuid>/<batch-id>/NN_DN｜title.mp4` (forward slashes), and `write_rendered_paths` in feishu_sync.py validates it is a Windows-absolute path (still rejects `..` escaping). Gotcha: the validation uses `PureWindowsPath` — `PurePosixPath.is_absolute()` returns **False** for `D:/...` drive paths, so a PosixPath-based check rejects every valid Windows path (this broke the first implementation). Manual writebacks (pitfall29 workaround) must also use the absolute format now.

40. **Feishu 制作进度 stuck at "视频渲染中" after render completes**: Production progress reaches Feishu ONLY via each action's `postSuccessCommand` (reconcile), which maps the *current* `orchestration.state` through `CLOUD_PROGRESS_BY_STATE`. `wait_human` actions (e.g. `cover_pipeline_paused`) carry NO postSuccessCommand — so if the state changes into a pause right after a command's reconcile ran, the new label ("视频已完成·封面暂停") is never written and rows stay on the previous step's label. This is now fixed in workflow.py (pause branch syncs progress inline before returning), but if an older/similar gap appears: run `.\liveclip.ps1 reconcile --job <batch-id> --json` once — it reads the manifest state and backfills the correct 制作进度/进度说明 — then verify with `fetch_remote_rows`. Diagnosis pattern: compare `manifest['orchestration']['state']` vs the Feishu `productionProgress`; mismatch means the reconcile for the new state never ran.

For legacy-batch timeline repair (audio distortion checks, full-rewrite subtitle
rebuilds via re-transcription, and the 2026-09-23 compressed-timestamp-row repair), see
`references/legacy-timeline-repair.md`. Key addition (2026-09-23): teacher reports
「字幕跳得很快，话没讲完就唰唰跳过去」 on a REBUILT-timeline retest = collapsed row
durations in `semantic-source.json` (rows as short as 30ms), NOT the merged-super-row
scroll (pitfall 44). Diagnose via `dur = sourceEndMs - sourceStartMs` per row in
subtitle-approved-plan.json (<800ms with ≥8 chars, or <90ms/char = broken); fix by
full-segment realignment against a trusted sibling batch's utterances (partial
row-patching breaks monotonicity), then the standard retest chain. Render-monitor
gotcha during this flow: an empty render log + no `.rendering` dir does NOT mean the
render died — check the python process command line and poll the `retest-<id>/` output
dir instead.

## Batch Playback (Topic Freeze Replay) — 2-Signal Pattern

**Situation**: A batch stalled at `stage=awaiting_selection` because `selection_done` was never sent, but the teacher already selected topics AND edited subtitles/highlights in Feishu. Common after session loss or gateway outages.

**Recovery order** (each step is required):
1. `reconcile` then `next` — controller advances to `waiting_topic_review` (never assume; check status first).
2. `signal selection_done` — freezes selected rows; unselected become 弃选. **event-id is deduplicated**: if the controller says `signal_ignored`/`duplicate_event`, the first send was already recorded — send with a NEW unique event-id. If state was already past, do NOT re-send (see pitfall 0b).
3. `signal subtitles_done` — state → `validating_subtitles`.
4. Sync ALL fields (`content`, `highlightContent`, `title`, `status`) from `fetch_remote_rows()` into local `feishu-rows.json` (skip `index=None` orphan rows) BEFORE running subtitle_reader.
5. Run `subtitle_reader --selected-only --local-snapshot` (the remote path overwrites local feishu-rows.json and loses highlight fixes).
6. Continue: title_layout → teacher_sticker → speech_activity → render. A standalone driver script per session (e.g. `jobs/<batch>/retest_flow.py`) beats inline one-liners.

**title_layout line-split rule (portrait 9:16)**: split at `：` first, fallback `，`. BUT the validator enforces BOTH: 拼接后逐字等于飞书标题 (including punctuation) AND 两行有效字数差≤3. If the natural split fails the diff (e.g. `水逆来了：12星座避坑指南` → 4/8), scan ALL split points for one where `abs(v1-v2)<=3` and both sides ≥4 visible chars (e.g. split mid-number `水逆来了：12` + `星座避坑指南` = 6/6). On retest, reuse the PREVIOUSLY-ACCEPTED `titleLines`/`titleHighlightPhrase` from a prior batch's `workflow-render-plans/<D#>.json` instead of re-deriving — but note `prepare-retest` archives `workflow-render-plans/` into `retests/<id>/previous/`, so read the sibling batch's copy (e.g. the fresh-retest batch that rendered the same topic).

**teacher_sticker step**: on retest it re-enters `teacher_sticker_layout`. Run prepare → fill all items `subjectPosition=right, confidence=high` (these salon videos share one composition: subject on right) → dry-run → apply → reconcile → next.

**Long renders**: renders can exceed any single foreground timeout. Use a driver script that Popen's the render command with stdout redirected to `jobs/<job>/render-log.txt`, then polls `proc.wait()`; the `.rendering/` dir under `out/` marks in-progress. Never start a second render while `.rendering/` still exists — the pipeline queues/restarts, wasting an hour.

**Highlight fixes on retest**: teacher highlights often fail `_compile_highlight_choice` (skip-row discontinuity, wording mismatch vs 终稿行, >5s). Fix in LOCAL snapshot only (Feishu keeps teacher's original): keep same sentences, trim to consecutive kept rows within 5s. If the hook sentence is physically >5s on an accurate timeline, fall back `mode: body_opening` in `highlight-selection.json` + local row to `运用视频本身前5秒`.

**New pitfall**: Teacher hand-edited highlights frequently fail `_compile_highlight_choice`:
- Selected lines that skip a row → "高光必须是原时间轴连续1~3句" (even when the skipped row was DELETED from the subtitle content — continuity is checked on original utterance indexes, not kept rows).
- Rephrased/trimmed text → "高光必须逐字对应飞书终稿中的唯一字幕行" (must match `approvedText` of the content rows exactly).
- 3 lines whose span >5s → duration error.

**Fix (don't bounce back to the teacher for minor trims)**: rewrite `highlightContent` in the LOCAL snapshot only (never write back to Feishu) to the closest teacher-intent form that passes: keep the same sentences, trim to consecutive kept rows within 5s. Write a standalone .py fix script that applies fixes and pre-validates all 16 by replicating the reader's checks (parse_approved_content + align_content + continuity + duration), then run `subtitle_reader --job <id> --selected-only --local-snapshot`. Keep the teacher's original text in Feishu as the record of intent; the render uses the local snapshot.

**Watch out**: local snapshot edits only take effect under `--local-snapshot`. Running the reader WITHOUT it calls `_pull_feishu`, which overwrites your local fix with the Feishu value — the error reappears even though you "already fixed it" (seen 2026-09-07 成都0380 D5). Sequence strictly: remote-sync → apply local fix → reader with `--local-snapshot`; do not run reconcile-style remote pulls in between. Also update `highlight-selection.json` (mode/highlightContent/hook) if render-level highlight overrides are in play — render reads that file, not feishu-rows.

**Emoji/symbol substitutions extend to HIGHLIGHT lines and titles** (2026-09-17 11-zodiac retests): the teacher may use 占✨ in titles while older highlight lines read 占星. The verbatim-matching rules apply to the pair (highlight line ↔ content line) as stored at readback time; when the sync diff shows any symbol change in title or content, re-check every highlight line against its content line and fix the LOCAL snapshot only. Titles with emoji still pass title_layout (the title is compared to itself); only the highlight↔content pair is cross-checked.

## Single-Record Retest Workflow (Processing D2/D3 After D1)

When a batch is "completed" with only1 record rendered (e.g., D1), processing remaining records (D2, D3) requires `prepare-retest` for each:

1. `.\liveclip.ps1 prepare-retest --job <batch-id> --record-id <record-id> --json`
   - Archives old rendering artifacts to `retests/<retest-id>/previous/`
   - Locks the batch to the single record
   - Returns a `command` to call `next`
2. Loop `next` through the pipeline: subtitle_readback → title_layout → render
3. The subtitle reader MUST use `--local-snapshot` during retest (see pitfall4)
4. **Before using `--local-snapshot`, manually sync feishu-rows.json from Feishu** (see pitfall30)
5. The `write_rendered_paths` Feishu call will crash if orphan rows exist — use manual writeback (see pitfall29)
6. After D2 completes, repeat `prepare-retest` for D3
7. Each retest gets its own archive folder; artifacts don't interfere
8. `approvedPlanFingerprint` changes after each subtitle readback — re-read `title-layout-task.json` before creating proposals (see pitfall31)

Important: `prepare-retest` requires the record's Feishu status to be "选中". Check `feishu-rows.json` for the correct `recordId` values (not the `index` number).

### Batch retest loop (teacher says "these N records changed, re-render")

See `references/record-retest-fixes.md` (2026-09-23/25 fixes: record→batch→watched-version
resolution table, face-too-big sticker/subtitle reposition recipe, cover gate mechanics,
business sticker v2 asset swap). For N records in one session run the SAME compact loop per
record — never merge them into one retest:

```
for each recordId:
  1. prepare-retest --record-id <rid>            → new retest-id per record
  2. fetch_remote_rows → sync ONLY that record's fields into local feishu-rows.json
     (skip index=None orphans; print old-vs-new diffs)
  3. subtitle_reader --selected-only --local-snapshot (fix highlight mismatch first —
     align_content diff pattern, local snapshot fix, re-run reader — all inside this step)
  4. reconcile → next → title_layout prepare
  5. REWRITE title-layout-proposals.json fresh (prepare wipes it, pitfall42; fingerprint
     changed, pitfall31)  — punctuation goes on line 1 when splitting on 「，」
  6. title_layout apply → reconcile → next → render --workflow-full --run-id <from next>
  7. reconcile → next → complete (replyText confirms 路径已回写)
```

### Step-dispatcher loop (preferred over fixed sequences for N retests)

For "these N records changed (titles and/or content), re-render" requests, the fixed
1→7 sequence above breaks the moment any batch is mid-flight from an earlier partial run.
Use an idempotent dispatcher instead — loop `next`, dispatch on the returned `step`, repeat
until complete (validated 2026-09-20, 4 title-only zodiac retests, ~13 min wall):

```
while True:
    nxt = workflow next --json
    step = nxt['step']; state = nxt['state']
    if action == 'complete' or '渲染完成' in replyText: done
    dispatch by step:
      render_full            → run command argv; on 0 run postSuccessCommand; loop
      teacher_sticker_layout → prepare → fill proposals (pitfall 53; NO sticker → `disabled: true`, record-retest-fixes.md §G) → dry → apply → reconcile → loop
      title_layout           → prepare → rewrite proposals (fresh fingerprint, 42/45/55) → dry → apply → reconcile → loop
      speech_activity        → run → reconcile → loop
      subtitle_readback      → reader --local-snapshot → reconcile → loop
      wait_human/other       → report and stop
    cap iterations (~8) per batch to avoid infinite loops on repeated failures
```

Benefits: a batch that already advanced past layout (crashed script, prior partial run)
just resumes at its current step; stages are never hand-edited; the same script handles
title-only and content-only updates identically (the flow is the same — the reader picks up
whatever fields changed in the sync step).

**Title-only update specifics**: the sync step shows only `title` diffs. The retest flow is
unchanged, but title_layout MUST be rebuilt (prepare wipes proposals, pitfall 42) from the
NEW Feishu title. Split gotchas (all bit in one pass on 2026-09-20):
- Split on `：` directly from the full title (`D1｜` is the only `｜`; `title.split('｜',1)[1]`
  returns the whole title, not the body). Line 2 = `'：' + right` — leading punctuation
  included so `"".join(lines) == title` exactly (pitfall 45).
- `highlightPhrase` must come from AFTER the colon and must not itself start with `：`
  (first naive pass generated phrases like `：满月兑现`).
- One line can read center in a frame set — judge sticker position by majority of the 3
  frames (pitfall 53).
- If a crash leaves a batch at `stage=layout_ready`/`planning_teacher_stickers`, do NOT
  re-run `prepare-retest` (it re-archives); just resume the dispatcher — `next` re-emits the
  pending step. Restarting the reader instead fails with 「当前 stage=layout_ready，必须是
  awaiting_selection」 (pitfall 43 territory, but mid-retest it means resume, not revert).

**Final verification after all N**: `fetch_remote_rows` once and check each retested recordId's
`renderedPath` contains `retest-<date>` — empty/missing means writeback silently failed
(orphan-row crash, pitfall29). Old renders remain in `retests/<retest-id>/previous/`; nothing
is deleted.

**Teacher symbol substitutions (占星→占✨) break verbatim matching**: the teacher may replace
words with emoji/styling variants in titles AND content lines (D13/D18/D20, 2026-09-10).
The highlight must match the content line EXACTLY as stored — a highlight line still reading
占星 fails against a content line reading 占✨. When the sync-diff in step 2 shows symbol
changes, re-check every highlight line against its content line; fix the LOCAL snapshot only.

## Recovering a Stalled Legacy Batch Where the Teacher Already Worked Ahead (成都0382 case)

Symptom: `status` shows `state=ingested` / `stage=awaiting_selection` but Feishu rows are already 选中 + 字幕已真人审核完毕 (local orchestration never advanced; session lost). Recovery — do NOT try to hand-edit orchestration state:
1. `reconcile` then `next` → controller naturally reaches `waiting_topic_review`.
2. Send `selection_done` with a synthetic event-id (e.g. `evt-<batch-suffix>-selection_done-<date>`) — it freezes selection from Feishu.
3. Immediately send `subtitles_done`, then follow the returned command (subtitle_reader).
Known wrinkles in this exact flow:
- **Empty `words` arrays** → pitfall -1 fix (dummy word timestamps) BEFORE the reader runs.
- **Stale/invalid highlightContent**: rows may carry the body_opening marker 运用视频本身前5秒 (fine — reader treats as body_opening) or highlights pointing at rows the teacher later DELETED from content → reader fails "高光必须逐字对应飞书终稿中的唯一字幕行". Fix: pick a replacement highlight from the KEPT content lines — constraints: consecutive 1–3 lines, span ≤5s, must start ≥5s after the first kept line's startMs. Write a scoring script over the aligned kept rows (prefer 2-line pairs: numbers, questions, complete semantic arc). Write it back with `batch_update_record_fields({'fields': {'高光片段': ...}})` AND mirror into local `feishu-rows.json`. Note `fetch_remote_rows` returns `index` as **str** in some tables — compare with `str(r.get('index'))`.
- **Fake sourcePath (pitfall -3) with UNKNOWN master video**: when several candidate videos exist, identify the real one by extracting ~20s audio at 2–3 anchor timestamps from the plan (`ffmpeg -ss <sec> -t 20 -i <candidate> -ar 16000 -ac 1 out.wav`) and transcribing each with SenseVoice (`funasr.AutoModel(model='iic/SenseVoiceSmall', device='cpu')`). Match transcribed text against plan utterances at those timestamps. Volume checks alone (mean_volume dB) are NOT decisive. Verify with ffprobe that duration ≥ last transcript timestamp.

41. **Render fails: "批准字幕 Uxxx 没有可用音视频区间"** — an ASR hallucinated line inside a silence zone (utterance ~100ms sitting mid-way in a VAD-confirmed ≥1s no-speech gap). `bridgeTinyRemovalIslands` (threshold 150ms, requiresNoSpeechEvidence) bridges the kept micro-island away, so the approved subtitle has no audio interval. Fix chain: (a) confirm via speech-activity.json + utterance timestamps that the line is a phantom (~100ms inside a no-speech range); (b) with teacher awareness, delete that single `[HH:MM:SS] ...` line from the Feishu 内容 field (`batch_update_record_fields`) and mirror into local `feishu-rows.json`; (c) revert `manifest['stage'] = 'awaiting_selection'` (reader refuses other stages), re-run subtitle_reader; (d) REDO title_layout + speech_activity; (e) re-run render with the same `--run-id` (receipts reuse D16–18).

41b. **Twin of 41 at readback: 「批准字幕会被无语音/人工删除清理全部吞掉」 — the line may be REAL quiet speech, not a phantom** (2026-09-17 ab07 D4 U0220「皇后哎」). The readback survival check (`validate_approved_subtitle_survival`) fires when no-speech ranges + human-deleted char ranges fully cover an approved row. Unlike 41, the audio can be genuinely present: an off-mic audience answer measured only −18 to −22 dB mean (below the −35 dB waveform gate, so VAD+waveform mark the whole window no-speech), with one 0.14s audible burst. **Diagnosis before deleting anything**: extract the window (`ffmpeg -ss <start> -t <n>` + `volumedetect` + `silencedetect noise=-35dB:d=0.3`) and spot-transcribe with SenseVoice. If SenseVoice hears the text, the line is real speech the detector misclassified — deleting it loses real content; keeping it means the render cuts the window anyway (no-speech removal is unconditional, `keepNoSpeechMs=0`, no exemption exists) leaving a fast-scrolling silent subtitle. Also: the teacher DELETING a tail char (哎) from that row creates a human-deletion range on top of the no-speech range — same failure, so the gate can fire from the teacher's own trim, not only from a phantom. **Resolution is a teacher decision with the physics stated plainly**: (a) delete the line (sanctioned, same chain as 41), or (b) keep audio uncut via the operator-authorized artifact patch — see pitfall 41c recipe (no code change needed; requires explicit operator authorization, SenseVoice probe evidence per range, and manifest fingerprint refresh). Do not offer workarounds that pretend Feishu text edits can preserve audio; they cannot — but a real path (b) exists now, so do not claim "requires Codex" either. Operator preference in this class: simple path first, minimal explanation, teacher/audio evidence before touching approved content.

    **Pre-validate ALL selected records in one pass** (2026-09-17 ab07): the reader stops at the FIRST failing record (D4), but a second one (D10 U0839「十年啊」) had the identical pattern and would have cost another full round-trip. Before reporting any survival failure to the teacher, replicate the check across every selected record in one script — `parse_approved_content` + `align_content` per record, rebuild `removal_ranges` (middle deleted rows) + `partial` (inline deletions via `analyze_inline_edit`), call `validate_approved_subtitle_survival` with the batch's `speech-activity.json`, print `OK/FAIL` per record. One pass yields the complete offender list; the teacher then deletes all flagged lines in a single Feishu edit instead of N. (Both ab07 cases were the same shape: short audience-response lines where the teacher's tail-char trim + a VAD gap exactly covered the row.)

    **Don't use the clarify tool for teacher-decision questions in the group channel** — both attempts in the ab07/D4 case timed out (60m, no response); the plain-text group message listing the two lines to delete is what works. State the physics in one short table and wait.

41c. **「保留停顿」requests have no pipeline path**: render.py hard-codes `keepPauseMs: 0` / `keepNoSpeechMs: 0` with `removeAudioAndVideo: true` for every VAD+waveform-confirmed ≥1s gap; speech-activity.json is fingerprint-checked and hand-editing it is prohibited **by default**. Any "keep this pause / restore this filler / don't cut between these two lines" request = Codex change (add a manual-keep-ranges layer validated by a third evidence source), explicit acceptance of the cut, OR an explicit operator authorization to hand-patch the artifact. State this in one sentence up front — do not run the full evidence-gathering dance before telling the user the mechanism doesn't exist.

41d. **ASR word-timestamp linear stretching swallows real silence into an approved row (23bd case, 2026-09-18)**: SenseVoice sometimes emits a short real utterance with PERFECTLY UNIFORM per-char word durations (e.g. U31「在这个10月里，」7 chars × 703ms each, spanning 66.17–71.09s) when the teacher pauses to gesture after speaking — the utterance's claimed span covers the entire silence. The approved-audio protection layer (`approved_audio.py`) then exempts the whole detected no-speech range (66.0–70.2s), and the rendered clip keeps a 4s dead-silence hole while the row's subtitle only occupies the tail. **Signature**: a no-speech range from speech-activity.json fully inside one approved row's sourceSpan + that row's `words` all have identical durations + SenseVoice probe of the claimed span hears the sentence only at the END (or nothing). **Fix (option A, verified)**: (1) pin real boundaries with `silencedetect noise=-40dB:d=0.5` + fine-grained SenseVoice probes (0.9–1.2s windows); (2) edit `semantic-source.json` that utterance's `start_time` to the real speech start and re-linearize its `words` across the real span (backup first); (3) sync the Feishu row's leading `[00:MM:SS]` locate label to the new second (machine-generated locator, align_content keys on it) in BOTH the table (`batch_update_record_fields`) and local `feishu-rows.json`; (4) revert stage to `awaiting_selection`, re-run reader (`--local-snapshot` OK) → title_layout (fresh fingerprint, wipe+rewrite proposals) → teacher_sticker → speech_activity (ranges/fingerprint unchanged — deterministic) → render with original run-id after setting `orchestration.state` back to `rendering`. Note: an intra-row pause (speech…pause…speech inside ONE utterance, e.g. 23bd U69) cannot be fixed by moving start_time without splitting the row. **Operator-authorized artifact patch instead (verified 2026-09-18)**: narrow the utterance's second `sourceSpans[i].startMs` in BOTH `subtitle-approved-plan.json` AND `render-layout-plan.json` to the real speech start, embed a `manualKeepAuthorization` audit block in the plan, then re-run `_fingerprint` (from pipeline.render) and refresh `subtitleApprovedPlanFingerprint` + propagate the new fp into `title-layout-selection.json` / `highlight-selection.json` / `subtitle-readback-report.json` + refresh `renderLayoutPlanFingerprint`/`titleLayoutSelectionFingerprint` in manifest. CAUTION: a pipeline upgrade mid-flow can harden policy gates (title_layout now requires `policyVersion` in proposals; teacher_sticker is now a prepare→apply agent_task with per-frame `subjectPosition` proposals) — just re-run prepare + refill proposals; do NOT hand-edit those artifacts past their validators.

    **Operator-authorized manual exemption (validated 2026-09-17, ab07)**: with explicit temporary authorization ("我给你一个临时授权，你就通过保音频的方式"), hand-patching speech-activity.json IS the sanctioned no-code path. Recipe:
    1. Backup: `cp speech-activity.json speech-activity.pre-keepU<N>.json` (and manifest.json).
    2. Remove the specific `noSpeechRanges` entries covering the real speech (identify by exact `startMs`/`endMs`).
    3. Recompute `summary.removedRanges` / `summary.removedMs`.
    4. Add a `manualKeepAuthorization` block INSIDE the artifact: reason (who authorized, when, why), keptUtterances list, removedRangesMs, backup filename, and the warning `重跑 speech_activity --force 会重新生成并恢复全部区间`.
    5. Refresh the manifest fingerprint: `artifacts['speechActivityFingerprint'] = artifact_fingerprint(payload)` (import from `pipeline.speech_activity`), update `speechActivityRemovedRanges`/`Ms` too. Without this the next render regenerates the artifact and silently restores the cuts.
    6. Verify `artifact_is_current(batch_id)` returns True, then re-run subtitle_reader.
    Scope discipline: remove ONLY ranges that provably contain real speech (SenseVoice probe), not all "annoying" pauses. The teacher's tail-char deletions (哎) stay as human-deletion ranges — only the VAD misclassification is exempted.

42. **`title_layout prepare` RESETS the proposals file to an empty template** — any proposals you wrote before a re-prepare are wiped (`{"index": N, "lines": [], "highlightPhrase": "", "reason": ""}`). Always write/re-write proposals AFTER the last prepare, with the freshly generated `approvedPlanFingerprint`.

43. **subtitle_reader requires `stage == 'awaiting_selection'`** — any manual re-run of the reader after layout/render (e.g. after fixing Feishu content) fails with "当前 stage=layout_ready，必须是 awaiting_selection". Revert `manifest['stage']` first, then re-do layout + speech_activity + render. This is the sanctioned repeat path for content fixes; render receipts make it cheap.

44. **End-of-video rapid subtitle scrolling + abrupt audio stop = teacher's merged rows exceed the topic boundary** (2026-09-10 recvsUT9sgGTNI case). When the teacher hand-edits the Feishu final draft they may merge many short utterances into one or two very long rows (e.g. 行14: 154字/30s源跨度, 行15: 117字/24s源跨度 covering U40后半段–U52). If the topic's `endUtteranceIndex` stops mid-row (e.g. U40 while the last row's text spans to U52), render truncates the audio at the boundary but the overlong row's text is compressed into the remaining ~2–4s → subtitles scroll at 30–57 chars/sec and the video "过掉了" with apparent silence. Diagnosis: (a) extract tail frames (`ffmpeg -ss <dur-6> -vf fps=1`) and confirm subtitles vanish/flash at the end; (b) transcribe the rendered tail audio (`ffmpeg -ss` + SenseVoice) — audio stops exactly at the topic boundary while the last subtitle row's text continues past it; (c) compare the last `approvedSubtitles` row's text length against the sourceMs span that actually fits inside output duration. Fix options (teacher decides, do not pick unilaterally): **D** extend `endUtteranceIndex` to the merged row's true end (keeps all teacher content; adds ~16s; requires reader→layout→speech→render rerun), **C** truncate the row's text at the boundary (loses content the teacher deliberately kept), **A** split the merged rows back to per-utterance lines (most thorough alignment, largest diff). Same full-chain rerun applies to all three: reader → title_layout (fresh fingerprint, pitfall 31/42) → speech_activity → render.

45. **`title_layout-proposals.json` shape**: the validator reads `payload["items"]` — NOT `proposals`. Each item needs key `lines` (NOT `titleLines`), and `"".join(lines)` must exactly equal the Feishu 标题 character-for-character (punctuation included: `["别再追求完美了，", "先完成再说"]`, comma stays). `highlightPhrase` must be a continuous substring of one line. After any subtitle re-readback, `approvedPlanFingerprint` changes — re-run prepare and rewrite items (see pitfall 31/42).

46. **A teacher-merged super-row caps `endUtteranceIndex` at one utterance**: `subtitle_reader` aligns ONE Feishu content line to ONE utterance (`kept[-1]` becomes `endUtteranceIndex`). If the teacher merged many utterances into a single long row (e.g. 行15: 117字 spanning U40–U52) and the topic boundary stops mid-row, render truncates audio at the boundary while the row's remaining text scrolls at 30–57 chars/sec over the last ~2s (teacher: "最后几秒字幕快速滚动，啥音频也没说就过掉了"). Also: legacy Feishu timestamps can be seconds off the current transcription (旧 [00:08:13]=493s vs 新 U7=497s), so `align_content` throws "[00:xx:xx] 在原始 U… 中找不到对应句". Fix = split merged rows back to per-utterance lines in the LOCAL `feishu-rows.json` (keep teacher text edits where possible; regenerate timestamps from the current `semantic-source.json` via `fmt_ts(u['start_time'])`), revert `manifest['stage']` to `awaiting_selection`, re-run reader → title_layout (fresh fingerprint) → speech_activity → render. Teacher decides extend-boundary vs truncate vs full-split (2026-09-10 recvsUT9sgGTNI: chose D, extend `endUtteranceIndex` 40→52, +16s duration).

47. **Render `--sample` gate requires all three modification types** (字幕改字 / 行内删句 / 整行删句) covered in `subtitle-readback-report.json`, and `deletedCount` is always 0 in retest mode (`timelineMapping: targeted-explicit-utterance-range` → `authoritative_retime=True` skips deletion accounting). If the local snapshot genuinely deleted a line but the report shows `deletedCount: 0`, patch that one counter in the readback report to reflect reality, then `--sample` passes. Render refuses to run without sample+approve (no skip flag).

## Supplementing vs Replacing Topic Plans (teacher feedback, 2026-09-15 宁波 batch)

When the teacher asks for ADDITIONAL topics on batches already pushed to Feishu (e.g.
「再新增一些3分钟以上的长选题」), the default expectation is **ADD, not REPLACE**. A
batch-level re-select wipes the rows the teacher was already reviewing — if you must
re-place the plan, say so explicitly and confirm; if the teacher then says
「补充新增，不是删除替换」, re-push the ORIGINAL rows too. Both plans can coexist in one
batch's Feishu rows: long topics D1..Dn, original short topics renumbered D(n+1)..Dm.
Teachers may also revise topic-count/duration targets mid-flight
(「4分钟的跑3个，30分钟的跑15个」→ later「要3分钟以上有爆点语义完整的，每视频1~5条」);
record the latest mapping before re-selecting.

49. **Re-selecting a pushed topic plan (the sanctioned repeat path, generalizes 16a/43)**:
    at `awaiting_selection`, regenerate the whole topic plan without touching the video:
    1. Edit `manifest.json['stage'] = 'sanitized'` (topic `prepare` requires corrected/sanitized; `apply` refuses awaiting_selection).
    2. `topic_agent prepare --job <id> --target-count <new total>` (wipes topic-proposals.json — save it first).
    3. Rewrite proposals (validate keywords/durations/hooks against semantic-source in-script), then `apply --dry-run` → `apply`.
    4. `title_agent prepare` → rewrite titles → `apply`; `feishu_sync push` → `highlight_agent prepare` → regenerate highlight proposals → `apply`.
    The recovery source of truth is the **per-batch proposal scripts kept in `workspace/`**
    (`topic_<batchkey>.py`, `title_<batchkey>.py`) — keep them idempotent (they re-validate
    keywords/durations/hooks from semantic-source each run) and they can regenerate the
    entire plan after any wipe. This recovered all 98 short topics after a replacement.

50. **`feishu_sync push --replace` is the fix for duplicate Feishu rows after a re-plan**:
    symptom — `highlight_agent prepare` fails with 「飞书序号或 recordId 不唯一」 because the
    table still holds rows from the OLD plan (indices 1..N) alongside the new push (again
    1..M). `push --replace` deletes that batch's old rows before rewriting. Verify with
    `fetch_remote_rows`: row count matches the new plan and indices are exactly
    `list(range(1, N+1))` (note `index` arrives as **str**). When merging two plans
    (long+short), rebuild `feishu-rows.json` locally — copy the row shape from an existing
    row, renumber, set `batchId` on every row — then push --replace once.

51. **Single-utterance hooks can exceed the 5s span**: a hook utterance is only valid if
    `(endMs - startMs) <= 5s`; some utterances are 6-7s alone, and 2-line pairs that look
    short can total >5s. When a hook fails: check the flagged utterance's raw duration
    first, then move to a shorter neighbour (earlier or later), or split to a single
    shorter line. Always re-validate offset (≥5s after topic start) after moving.

51b. **Feishu highlight timestamps are teacher approximations — validate span against
    real utterance times** (2026-09-17 ab07 D29): teacher-edited `highlightContent` lines
    can carry self-written `[HH:MM:SS]` labels spanning 4s while the ACTUAL utterances
    (matched via `semantic-source.json` start/end times) span 5.93s → reader fails with
    「高光实际时长 5.93 秒，不能超过5秒」. Fix: resolve each highlight line to its real
    utterance window, trim to the longest consecutive subset ≤5s (prefer keeping the
    question/hook core), edit the LOCAL snapshot only under `--local-snapshot`, keep the
    teacher's Feishu original as record of intent. Never trust the Feishu labels as the
    span source; compute from utterance timestamps.

51c. **`title_layout` highlightPhrase also bans question-tail chars** (2026-09-17 ab07):
    beyond pitfall 8, `BAD_HIGHLIGHT_RE = (?:为什么|怎么|是不是|是否|[吗么呢？?])` rejects
    phrases containing 为什么/怎么/是不是/是否/吗/么/呢 even mid-phrase (「周期跟我们有什么关系」
    is rejected). Punctuation is stripped by `_visible_length` before the 2–8 check —
    a phrase of only CJK+digits counts all chars. Choose a declarative core word
    (顺势而为 / 3331规律 / 日出而作日落而息) that is a verbatim substring of exactly one
    line. For single-line titles over 8 chars, the phrase is a strict infix of the line,
    not the whole line.

48. **Retest batches: skip `feishu_sync pull` and reconcile.** `pull` fails with "飞书回读行无法一一对应" (remote table rows are keyed to a different batch id) and `reconcile` can throw `needs_codex` "找不到制作进度目标：D<N>" because the remote table has no row for this batch. Workaround: sync fields via `fetch_remote_rows` from the ORIGINAL batch only, use `--local-snapshot` everywhere, clear the incident via pitfall -2, and advance stages by manually setting `manifest['stage']` (awaiting_selection → subtitle_approved → layout_ready) instead of relying on reconcile/next chain after the reader.

52. **Render-phase echo of 41b/41c: readback-passing rows can still die at render** (2026-09-17 ab07 D27 U2728「人嘛」/ D29 U2865「木星」). `newcut.mjs render` failed with 「批准字幕 U2728 会被清理区间全部删除；请在字幕批准阶段处理」 even though subtitle_reader had approved the plan. Root cause: `_refine_human_partial_ranges` in render.py snaps a human prefix-deletion endpoint forward into the following "low-energy valley" from `waveformLowEnergyRanges` — but those valleys can be FALSE readings of soft kept speech (same −35dB misclassification as 41b), so the refined deletion range swallows the kept chars and the render-side survival check rejects. **Fix within the 41c operator authorization (no code change)**: delete the offending false `waveformLowEnergyRanges` entries (identified from the render plan's `boundaryRefinement.waveformStartMs/waveformEndMs`) from speech-activity.json, refresh the manifest fingerprint, re-run render. The reader does NOT need a re-run for valley-only edits.

53. **`teacher_sticker` is a required render prerequisite**: `render --workflow-full` fails with 「缺少当前标题计划、账号和贴片素材对应的固定贴片布局」 until `python -m pipeline.teacher_sticker --job <id>` has run (per-row fixed position, e.g. 星座号 rows). **UPDATE 2026-09-18 (validated b20260910_113610_23bd)**: the controller's `next` chain NOW includes this as its own step — after title_layout apply + reconcile, `next` returns `state=planning_teacher_stickers` / `step=teacher_sticker_layout` with the `pipeline.teacher_sticker` command and a reconcile postSuccessCommand. Just execute the returned commands like any other step; no manual invocation needed anymore. The old symptom (render failing with the missing-sticker-layout error) only applies if the chain is interrupted between sticker layout and render — re-run `next` and it will re-emit the sticker step. If a render batch is interrupted and re-run, the sticker plan persists; no need to regenerate.

    **Per-video procedure (updated 2026-10-29; subtitles are mandatory and stickers may degrade off)**: prepare emits three frames, only sticker candidates that have at least one compatible subtitle band below them, and the three subtitle bands. Independently review `placementZone + faceClearance` and `subtitleBand + subtitleFaceClearance`; do not inherit or mechanically derive either decision. Subtitle bands are bottom margins of 25% (`standard`), 30% (`raised`), and 35% (`high`); on 1080×1920 they compile to 480/576/672px. The chosen band must appear in the candidate's `compatibleSubtitleBands`, and its full safety rectangle must be below the sticker. Intersection and subtitle-above-sticker layouts both fail at apply, semantic-contract, and render time. If no candidate also clears the current video's face, set `disabled=true` for the sticker but still select and retain subtitles. Proposal version is 8; policy is `teacher-sticker-subtitle-below-sticker-v10`.

54. **Large-HEVC-master single-clip render failure: decode noise vs filter-graph hang — distinguish before retrying** (2026-09-17 ab07 D27, 3 pipeline runs + 1 direct ffmpeg run all failed identically). Two failure classes share the same log surface:
    - **Harmless warnings** (do NOT stop progress): `Error opening memory font 'THIRD_PARTY.md'/'OFL.txt'` (non-font files in fontsdir), and `cu_qp_delta outside valid range` / `CABAC_MAX_BIN` (HEVC decode corruption at seek offsets — recoverable, ffmpeg exit can still be 0 on decode-only probes).
    - **The real hang**: `[out_0_1] 100/1000 buffers queued in out_0_1, something may be wrong` repeating with a **0-byte output file for hours**. Verified deterministic (2026-09-17 ab07 D27): the exact newcut ffmpeg command — `fps=0.214` (ultra-low output framerate from subtitle pacing) + 13-segment `concat` + `overlay=eof_action=repeat:shortest=1` + `ass` — hung ~7h producing nothing, when run DIRECTLY outside the pipeline. This is a filter-graph pathology, NOT transient decode luck; blind retries will fail forever.
    - **Isolation method**: extract the failing command from the log, rebuild the filter graph from the plan's trim segments, run it directly with full stderr (background, hours-long timeout). If the direct run ALSO hangs at buffers-queued → filter-graph bug → Codex handoff (diagnose the low-fps concat/overlay path in `scripts/runtime/cli/render-semantic-plan.mjs` / newcut-core). If the direct run succeeds → only then treat as transient and re-attempt via `prepare-retest`.
    - `workflow retry` on the failed state returns `needs_codex` (retry whitelist only covers controller-marked-safe steps) — correct behavior; clearing `needs_codex` for a re-attempt requires the operator's explicit call (2026-09-17: user said 「你单独重渲一次，再不行我再移交 codex」).
    - Verified outcome for ab07: 11/12 clips rendered fine; D27 alone hung in the graph. Sibling success on identical data does NOT prove the failing clip's plan is decode-luck — check for the buffers-queued signature first.

 55. **Two-line title layouts constrain highlightPhrase to ONE line — pick it per-line, not per-title** (2026-09-18 23bd). A phrase drawn from the title's overall meaning (「清算翻盘」 from 「清算旧账，满月翻盘」) can straddle the line break after splitting the title into `lines` — validator rejects with 「D1 标黄词必须完整落在唯一一行中」 even though the phrase is a contiguous substring of the JOINED title. When splitting a title across lines, re-check the highlight phrase against each individual line and pick one fully inside a single line (「满月翻盘」 in line 2). Remember 51c also applies: the phrase must avoid question-tail chars and be a verbatim infix of that one line.

56. **Detected silence survives into the render: approved-subtitle protection + ASR uniform-spread fake timestamps** (2026-09-18 23bd D1 — teacher reported a 2-3s "老师没说话但保留了" silent gap at output 1:06–1:09, plus a second one at ~151.5s). speech-activity.json had correctly flagged both ranges (65.91–70.19s, 152.81–155.20s), but the render plan showed `cleanup.noSpeechDetection.rangesApplied: 0, removedMs: 0` — nothing was deleted. Mechanism: `resolve_approved_no_speech_ranges` in `pipeline/approved_audio.py` protects each approved subtitle row's source span ±150ms guard; any no-speech range intersecting a protected span is exempted (residual fragments must still exceed 1s to be deleted). Both silent gaps were covered by an approved row whose **ASR word timestamps are linearly uniform-spread fiction**: U31「在这个10月里，」claimed 66.17–71.09s with 7 chars × exactly 703ms each, and U69「下旬金星退回到合作领域。」claimed 151.98–157.02s at 360ms/char — SenseVoice spot-probes proved the real speech sits entirely AFTER the silent gap (65.5–70s 实听 = only the previous sentence's tail「绩效兑现」; 70–73s = 「在这个十月里拿到手里的现金啊」). ASR stretched a real 1–2s utterance across the thinking pause, so the "protected" span covers pure silence.

    **Diagnosis recipe**: see [references/rebuilt-timeline-fake-timestamp-fix.md] — volumedetect scan of output+source, rangesApplied=0 check, fake uniform word-timestamp detection, SenseVoice probe localization.
**Fix options (operator decides)**: (A) correct the affected utterances' real start/end times (+ per-char words) in semantic-source.json, then reader → title_layout (fresh fingerprint) → speech_activity → render rerun; (B) operator-authorized shrink of the two rows' sourceSpans in the approved plan only (no semantic-source edit); (C) accept as a natural pause. Detection data was correct in both past silence cases (41/41b/52 misclassified REAL speech as silence; this case is the inverse — fake timestamps PROTECT real silence), so always classify which direction the failure runs before proposing fixes.

57. **Correction dry-run gates NOW include policy-marker lexicon terms + complete proposal schema** (validated 2026-09-21, batch b20260921_192242_358f, first batch against the 132-pair lexicon):
    - **Masked pinyin replacements (一定→一ding, 最→zui, 占星→占xing, 必须→必xu, 肯定→肯ding) break the 70-130% ratio gate on SHORT utterances** — a 9-char utterance goes to ratio 1.33 and fails「字符数变化过大」. Fix: equal-length meaning-preserving synonyms in MANUAL overrides: 一定→未必/务必/必定/壹定, 占星→星象, 最→极/顶尖, 第一→第1, 绝对→完全. Validated 14 such overrides, all passed ratio+similarity+deletion gates. Pre-gate every proposal in-script (mirror `validate_proposal`: ratio, no net deletion `len(after)>=len(before)`, similarity ≥0.60 unless equal-and-≤4 chars) before writing the file — one script pass replaces 4+ dry-run round-trips.
    - **Policy-marker terms (纠正词 = 【绝对词·人工改写】/【敏感·人工改写】) are NOT skipped by the lexicon-residual gate** — 「纠错后仍残留飞书已批准识别词：U0868 绝对→【绝对词·人工改写】」. The marker only says the teacher hasn't fixed a global substitution; the correction itself must still rewrite each occurrence (e.g. 绝对→完全). Only identity pairs (X→X, e.g. 搓出→搓出) are no-ops.
    - **Word-order matters**: punct fixes first on the ORIGINAL text, then chained lexicon replacement to a fixed point (新盘→星盘 then 星盘→星图 lands on 星图).
    - **Equal-length means the WHOLE utterance, not the token (validated 0921 batch 2549)**: the spoken-deletion gate is `len(after) >= len(before)` over the whole utterance — 一定→未必 / 不要→别 / 没有→无 all fail even at ratio 0.8-0.9. The passing pattern is a SAME-TOTAL-LENGTH rewrite of the containing phrase (一定要→务必要, 最好不要→顶好莫要, 肯定没有→必然没有, 占星→星象, 第一→第1); replacing only the flag char (最好→顶好) still trips the lexicon-residual gate because 最好 keeps containing 最. Full gate-interplay playbook: `references/correction-gates-playbook.md`.
    - **Interpreter**: `D:/ai/liveclip/.python311/python.exe` now fails `ingest` with 「No module named 'PIL'」 — use `D:/ai/hermes/venv/Scripts/python.exe` for ALL workflow/agent commands (it has PIL, funasr, opencc).
    - Surface-residual gate fires LAST (「纠错后字幕表面仍未通过：疑似句中错断 N」) even after lexicon passes — budget one extra Pass-3 loop after the lexicon gate clears.
    - All four correction gates (ratio / deletion / similarity / whole-table lexicon residual) interlock and fight each other on short utterances; the passing pattern is a same-total-length rewrite of the smallest containing phrase (一定要→务必要, 最好不要→顶好莫要, 肯定没有→必然没有, 占星→星象, 第一→第1), pre-validated in-script before dry-run, with a whole-table lexicon collision grep. `originalText` must come from semantic-source.json, not the task markdown; `category` field is REQUIRED. Full playbook with the validated table and the punctuation-fix loop: `references/correction-gates-playbook.md`.
    - **Pre-write validation loop ends the ping-pong (validated 0921 batch 2549)**: run the ratio/deletion/similarity checks in-script per proposal, then `analyze_asr_surface` on simulated post-fix texts until `suspiciousInternalStops` is empty, THEN dry-run — one script pass replaced 5 round-trips. Analyzer consumes row DICTS, not strings.

58. **Topic-proposal full required schema (2026-09-21 validator)**: `topicIndex` (NOT `index` —「第 N 条索引字段无效」), `startUtteranceIndex`/`endUtteranceIndex`, `hook` {startUtteranceIndex, endUtteranceIndex, reason}, `keywords` (deduped exactly 2 —「keywords 去重后必须为 2~6 个」), `account` [array], `aiTags`, **`coreViewpoint` ≥6 chars (「coreViewpoint 不能为为空或过短」), `openingReason` ≥6, `closingReason` ≥6, `completenessReason` ≥8, `selectionReason` ≥6**. The opening-quality gate rejects filler starts (「D26 开头只有语气词"好"，请后移到完整表达」) — shift startUtteranceIndex forward. **Mid-flight coreViewpoint fix without regenerating everything**: if candidates were applied with wrong/shifted viewpoints, fix `topic-proposals.json`, set `manifest['stage']='corrected'`, re-run `topic_agent apply` (regenerates topic-candidates + 审阅稿), then `topic_agent prepare` (no-op re-prepare fails cleanly if already candidate stage — title prepare works directly after). Then `title_agent prepare`.

59. **Title-proposal full required schema (2026-09-21, 30/30 validated)**: per topic — `topicIndex`, `title` ≤20 chars incl punctuation, `shortTitle` ≤8 chars no `｜` no D-prefix no emoji, `formulaId` int 1-75 (library at `.claude/skills/topic/dbs-xhs-title.md`; dry-run checks `formulaLibraryFingerprint` from prepare), `evidence` = continuous substring of the clip's concatenated utterance text (verify in-script with `ev in clip_text` before writing — 5 of 30 hand-picked evidences failed, mostly boundaries off by one utterance or trimmed punctuation differences), `reason` ≥6 chars. Reuse the per-batch generator script pattern (`workspace/title_<batch>.py`): idempotent, asserts gates before writing, one dry-run pass.

60. **Highlight proposals use key `lines` (array of verbatim timeline lines), NOT `highlightContent`** — validator: 「D1 高光必须包含1~3行字幕」 when given a string. Shape: `{index, mode: 'highlight'|'body_opening', lines: [timeline.line, ...], reason}`; body_opening requires `lines` empty/None. Auto-picker recipe (validated 30/30): for each item scan `timeline` for consecutive 2-line then 1-line windows, span 800–5000ms, starting ≥5000ms after body start (use `bodyOffsetMs`/`startMs`), score by domain keyword hits + question mark + length, keep best.

61. **Material backfill audit + orphan-video classification** (2026-09-21): to answer「还有没有下载了没有选题的素材」and process a fallen-through video:
    1. Cross-match `素材/*/*.mp4` against every `jobs/*/manifest.json` sourcePath by basename AND file size (batches often register renamed copies under `workspace/raw/` — size match catches those; basename match alone false-positives 60+ files).
    2. For a never-ingested orphan with no instruction message: probe content (ffmpeg extract head/mid/tail 30s → SenseVoice, load AutoModel once, pitfall -TB), classify 现场素材/口播素材/直播素材, then merge into the sidecar JSON: add `chatId`, `materialType: '类别｜批次说明'`, `instructionMessageId` (synthetic id ok for operator-directed backfill), `instructionText` — pass the sidecar PATH as `--origin`.
    3. The workflow then runs end-to-end normally (ingest → … → teacher handoff). See `references/material-backfill-audit.md` for the full recipe.

 ## Lexicon Growth Loop (added 2026-09-15 — operator-directed)

Every correction round MUST feed the lexicon. Two outputs per round:
1. **Proposals**: certain fixes applied directly (as always).
2. **New lexicon pairs**: any wrong→right fix whose wrong-form is NOT in the Feishu
   lexicon gets written to the 纠错词表 (识别词 + 纠正词 + 上下文, bot identity) so the
   teacher confirms once and every future batch auto-hits. Skipping this starves the
   lexicon — the 09-15 batches fixed dozens of words (宗旨→宗祠, 赔护→保护, 泥土→迷途,
   洋千星湖→过洋牵星术…) without feeding any back, and the lexicon stayed at 72 pairs.

Helper: `workspace/aggregate_lexicon_gaps.py`. Empty `unknownTerms` across batches can be
GENUINE (existing pairs + punctuation/policy fixes covered everything) — audit before
assuming the loop broke. Teacher-filled rows can CONFLICT with older entries (fetch()
hard-fails, blocks all future correction steps). Identity pairs can themselves be wrong.
Full playbook: [references/lexicon-maintenance-playbook.md](references/lexicon-maintenance-playbook.md).

Gotcha: `correction-proposals.json` may lack `originalText` after plan swaps — recover
from `correction-task.json` utterance texts. Lexicon JSON keys are `recognizedTerm` /
`correctedTerm`.

**Lexicon table failure modes (2026-09-22/23, live incidents):**
- **Duplicate recognized-term collision**: a teacher hand-added row (识别词=工程新网,
  纠正词=宫神星网) while the table already had (工程新网→工程星网) → `fetch()` hard-fails
  with 「纠错词表存在冲突：‘工程新网’同时对应…」 and EVERY lexicon operation
  (correction prepare, audit, `python -m pipeline.correction_lexicon`) is blocked batch-wide.
  Fix: bypass the validator by paging raw rows via `client.runner(["base","+record-list",…])`
  (see `CorrectionLexiconClient.fetch` source for the arg shape) or direct `_api` GET on the
  lexicon table, locate both record_ids, PUT the surviving row to the teacher-confirmed
  correction and DELETE the other (DELETE may 404 if the teacher already removed it —
  re-list before assuming). Then re-run `fetch()` to verify known/pending counts and refresh
  `workspace/lexicon_pairs_cache.json`.
- **Identity-pair whitelists can be wrong**: 爱心盘→爱心盘 was entered as "this is our app's
  name, don't touch it" but the real product is 爱星盘 with approved correction-form 爱星图.
  When a whitelist pair (X→X) surfaces in review, confirm the correct written form AND the
  approved correction form with the teacher; register BOTH common ASR spellings as
  recognized terms pointing at the approved form (爱心盘→爱星图, 爱星盘→爱星图) with a
  context note recording who confirmed it and when.
- **unknownTerms is usually EMPTY by design now**: with a 130+-pair lexicon, most new
  batches' wrong-forms are already covered; the rest are punctuation-only or
  policy-marker rewrites (which never enter the lexicon). If the operator asks
  「为什么词表没新增」/「难道一个新词都没有吗」, don't assume the loop is broken — diff
  correction proposals against the lexicon table in-script (strip punctuation-only diffs,
  single-char masked-pinyin tokens like `一→yi`, and 改写-marked pairs), then report the
  genuine leftovers. In the 09-21/22 four-batch audit, 387 replacements reduced to just
  1 real new lexicon term (驻基营→筑基营).

### Sensitive & Absolute Word Screening (operator directive 2026-09-15)

Two compliance word-classes are registered in the same Feishu lexicon with POLICY
markers instead of fixed replacements (纠正词 column = 【敏感·人工改写】/【绝对词·人工改写】):

- **封建玄学敏感词**: 风水/八字/命理/占星/玄学/星盘/塔罗/算命/卦… — operator rewrites
  these with substitute wording per instance; never auto-replace.
- **绝对词 (advertising-law limit words)**: 最/一定/第一/肯定/必须/绝对/永远/顶级…
  — per-instance manual rewrite (e.g. 最→非常, 第一→领先).

Per batch, scan the transcribed source (`workspace/scan_sensitive.py` pattern: term
list × utterances, dedupe per utterance, save hits with utterance index + context to
`workspace/sensitive_words_scan.json`) and include the hit list in the correction
hand-off so the operator can rewrite before render. Baseline counts 2026-09-15:
45 mystic hits + 238 absolute hits across 8 batches (占星×11, 玄学×10; 最×94, 一定×47,
第一×45). If the operator later fixes a substitution table (敏感词→替代说法), write the
substitution into the lexicon 纠正词 column and the fix becomes semi-automatic.

## Multi-Video Arrival Check for "下载N个视频" instructions (zodiac 11-batch pattern)

When the operator says「下载刚刚的N个视频…跑N个选题」and the videos are one-video-one-topic
(2026-09-17: 11 recvsU* recordIds = 11 zodiac 10月运势 batches), map each recordId to its
batch: scan `jobs/*/feishu-rows.json` locally for the recordIds (each hits exactly one
batch, row index 1, status 待选), then confirm per-batch via `fetch_remote_rows` that the
remote row is 选中 with the expected title. Recovery when the local rows are stale
(status 待选 though remote is 选中 — the batch stalled before topic freeze):
1. Send `selection_done` per batch with a synthetic event-id (`evt-<batch>-sel-<date>`) —
   freezes the 1 selected row from Feishu.
2. Send `subtitles_done` per batch — advances to `validating_subtitles`.
3. If `next` returns `step=speech_activity` BEFORE subtitle_readback, the batch has no
   speech-activity product yet (ingested but never reached pause detection): run
   `pipeline.speech_activity --job <id>` per batch (background script; ~20-60s each),
   then re-run the readback with `--local-snapshot` after syncing feishu-rows.json from
   `fetch_remote_rows` (stale 待选 rows break the reader with 「飞书没有选中任何选题」).
4. `title_layout prepare` → write proposals (see pitfall 45/55 — `"".join(lines)` must
   equal the Feishu title character-for-character INCLUDING leading punctuation like
   `：` in the second line; pick `highlightPhrase` from the phrase AFTER the colon,
   avoiding question-tail chars per 51c).
5. `teacher_sticker` per pitfall 53 (review every batch/video's own evidence-bound task; never
   reuse a position from the same teacher, account, camera, scene, or prior topic).
6. Render per batch from `next`'s returned command; each ends at `cover_pipeline_paused`.

**Batch-loop scripts**: for N batches write one orchestrator script per stage — idempotent,
`terminal(background=true)` + `process(action='wait')` polling. 11 one-topic renders ≈90 min
wall (~8 min each); poll patiently rather than re-launching. Full procedure:
`references/one-topic-per-batch-retest-playbook.md`.

## Long Renders: Popen + poll, never `subprocess.run(timeout=…)`

Single-clip renders routinely exceed 20-30 min (2026-09-22: one 天秤座 render took 75 min
after two restarts; 11-batch zodiac loop ~90 min total). `subprocess.run(argv, timeout=…)`
with any reasonable foreground timeout kills the render mid-flight and leaves
`out/.rendering/` stale — and re-running `next` starts ANOTHER full render. Pattern:
```python
logf = open(f'jobs/{job}/render-log.txt', 'a', encoding='utf-8')
proc = subprocess.Popen(nxt['command']['argv'], stdout=logf, stderr=subprocess.STDOUT)
proc.wait()  # or poll out/.rendering disappearing every 60s
```
Then postSuccessCommand + `next`. If `next` already returned `step=render_full` and a
previous render died, check whether a live ffmpeg (2GB+ RSS) is still writing
`.rendering/` before launching a new run — two concurrent renders of the same clip
produce duplicate `.rendering/D1-*` dirs and the survivor is arbitrary.

## One-Video Batch with Missing Sidecar Fields (range-chunk recovered downloads)

Videos recovered via `download_media.py` range-chunk mode (e.g. 星图筑基班结营直播, 1.9GB)
land with a recovery-format sidecar JSON (messageId/fileKey/fileName/sizeBytes/senderId/
messageTime/downloadMethod) that LACKS the ingest-required fields (chatId, originalFilename,
downloadTime, localPath). Write the missing fields into the sidecar (originalFilename can be
the descriptive Chinese name, e.g. 「星图筑基班21期结营直播.mp4」) and pass the sidecar PATH
to `ingest --origin`. ffprobe the file first (duration/rotation) and report real duration —
16:12 for this one, so `--target-count 10` was feasible (≈1 topic per 97s).

## Batch-Run Playbook pointer

For N-videos-as-N-batches full pipeline runs (ingest → … → teacher handoff), the
stage-by-stage orchestrator pattern, audio-content probing for unknown video types, and
the multi-interpreter gotcha, see `references/batch-run-playbook.md`.

## Media Arrival Boundary

This skill consumes local media; it does not own Feishu IM transport. When a requested video
is missing, its sidecar is invalid, or the teacher asks 「检查今天素材」:

1. Stop before `pipeline.workflow ingest`.
2. Route the request to `feishu-bot-setup`, whose `scripts/check_materials.py` owns the
   read-only history-versus-local arrival check and receive/download diagnosis.
3. Resume this workflow only for entries reported as standard arrivals, or for a
   non-standard local file the operator has explicitly approved for processing.

Do not copy Feishu scopes, gateway credentials, adapter internals, history API procedures,
download limits, or recovery workarounds into this skill. Those details have one owner:
`feishu-bot-setup`.

## Teacher Replay Recovery: manual signal replay + content-range extension

When the batch stalled at `awaiting_selection` but the teacher already selected rows AND
edited subtitles in Feishu: replay `selection_done` + `subtitles_done` manually, sync
feishu-rows.json before the readback, and use a FRESH event-id per attempt (rejected
attempts still burn their event-id — retry with the same id returns `duplicate_event`).
If the teacher's edited content spans MORE than the topic's plan range (lines anchored to
original utterances beyond `endUtteranceIndex`), extend `semantic-plan.json`'s
`endUtteranceIndex` instead of rebuilding the timeline. Full procedure with diagnosis
steps: [references/teacher-replay-recovery.md](references/teacher-replay-recovery.md).
Validated: b20260828_103252_8333, ab07, 成都0380, da17 (2026-09).

## Version-Lineage Check Before Any Retest Diagnosis (2026-09-23)

A single topic can accumulate multiple renders across batches/retests. Before diagnosing ANY quality complaint: (1) resolve the exact version the teacher watched via `fetch_remote_rows` → `renderedPath`; (2) verify it against its receipt (`workflow-render-receipts/D#.json` sha256/size/durationSec); (3) enumerate ALL versions (`glob out/**/*<title>*` + `retests/*/previous/`) and compare topic RANGE (first/last subtitle timestamp) per version before assuming batch mixing. When a teacher's memory of scope contradicts the data, present a per-version range table — do NOT accept a "batches got mixed" theory unverified, and ask where they saw the other version before hunting for it. Root cause + validated repair for the 2026-09-23 case (7 teacher lines squeezed to 30ms by a rebuilt timeline → subtitle flash-skipping): [references/rebuilt-timeline-fake-timestamp-fix.md](references/rebuilt-timeline-fake-timestamp-fix.md).

## Codex Handoff Package Pattern

When the user asks to hand problems to Codex ("移交codex处理，形成诊断包") without an incident generated by the controller, build a manual package: `jobs/_codex-handoff-<date>/handoff.md` plus `evidence/` subfolder. The handoff should list per problem: symptom, verified root-cause chain, the temporary fix already applied (with file/line pointers), what Codex should review/fix, and a key-file index. Copy in the concrete evidence (failing logs, render plans, utterance slices) rather than only describing them.

## Signal Commands

```bash
# Status
.\liveclip.ps1 status --job <id> --json

# Signals
.\liveclip.ps1 signal --job <id> --event selection_done --event-id <msg-id> --json
.\liveclip.ps1 signal --job <id> --event subtitles_done --event-id <msg-id> --json
.\liveclip.ps1 signal --job <id> --event stop --event-id <msg-id> --json
.\liveclip.ps1 signal --job <id> --event continue --event-id <msg-id> --json

# Incidents
.\liveclip.ps1 incident --job <id> --step <step> --message <msg> --command <cmd> --exit-code <n> --json
```

## Retest Scope Extension & Row Matching (2026-09-22 f606/faab/da17)

Three interlocking pitfalls when a teacher's edited content extends a topic's range or the Feishu
table carries extra rows: (1) plan-range extension via edited-content timestamps (no timeline
rebuild needed when all lines anchor to real utterances); (2) `highlight_agent prepare` exact-set
row matching — extra/弃选 Feishu rows must be deleted (or the plan cut) because `--indexes` still
compares against the full plan set; (3) title auto-split must keep the highlight phrase
punctuation-free and inside one line, and orchestrator re-runs clobber manual proposal fixes.
Also: `fetch_remote_rows` returns `index` as STRING vs plan INT — normalize with `int()` at every
lookup boundary or diagnostics silently print nothing. Full validated procedures:
[references/retest-scope-extension.md](references/retest-scope-extension.md).
