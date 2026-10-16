# Quality Check

## Content

- Read every selected range in context.
- Preserve necessary question, subject, evidence, example, and final conclusion.
- Do not truncate a viewpoint to hit a preferred duration.
- Confirm the hook is a verbatim quote, contains one to three consecutive sentences, starts after the first five seconds of the pause-cleaned body, and appears again in the body.

## Boundaries

- Preserve natural pre-roll and tail padding.
- Confirm the first and last spoken characters are audible.
- Confirm the ending includes the final semantic conclusion, not only a grammatical stop.

## Cleanup

- Automatic cleanup must use the current source-bound FSMN-VAD audit; every no-speech interval strictly longer than 1 second is removed in full from audio and video, with no retained pause. Detected speech is never removed automatically.
- Reject any automatic deletion of spoken fillers, stutters, emphasis, or semantic content.
- Listen for abrupt audio or visual jumps after cleanup.

## Captions and titles

- Bottom captions keep a fixed font size and use at most two lines; overflow becomes a later timed caption event.
- Caption edges contain no punctuation.
- Caption chunks are complete phrases and do not split words.
- Explicit title lines each express complete meaning.
- Title and captions remain inside safe areas and do not cover faces.

## Output

- FFprobe can parse every MP4.
- Duration is positive and plausible.
- No unexpected black frames, silence, or A/V drift.
- Keep edit plans and resolved clip JSON for audit.
