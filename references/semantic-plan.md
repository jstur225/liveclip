# Semantic Plan Contract

Use raw `U` indexes from `语义审阅稿.md`. Do not type rounded seconds.

```json
[
  {
    "index": 1,
    "title": "Short grounded viewpoint title",
    "titleLines": ["Complete topic line", "Complete conclusion line"],
    "shortTitle": "8-char summary",
    "videoDescription": "Short grounded viewpoint title\n#陈安逸 #星图深处 #疗愈商业 #主题Tag一 #主题Tag二",
    "publishTags": ["#陈安逸", "#星图深处", "#疗愈商业", "#主题Tag一", "#主题Tag二"],
    "coreViewpoint": "One-sentence claim grounded in the selected transcript",
    "account": ["商学院商业号"],
    "startUtteranceIndex": 120,
    "endUtteranceIndex": 138,
    "hook": {
      "startUtteranceIndex": 131,
      "endUtteranceIndex": 132,
      "appeal": ["counterintuitive", "clear benefit"],
      "reason": "Why this exact quote is the strongest opening"
    },
    "transition": {
      "durationMs": 300,
      "preset": "dip-to-black"
    },
    "cleanup": {
      "enabled": true,
      "removeUtteranceRanges": [],
      "removeWordRanges": []
    },
    "subtitleCorrections": [],
    "reason": "Why this complete viewpoint is worth publishing"
  }
]
```

## Cleanup

Automatic cleanup only consumes the source-bound `speech-activity.json` audit. A continuous FSMN-VAD no-speech interval strictly longer than 1000ms is removed in full from both audio and video, with no retained pause. Subtitle blanks and ASR word gaps are not speech detectors. Spoken fillers, stutters, false starts, and semantic repetitions remain unless explicitly deleted by the human Feishu transcript. Use `removeUtteranceRanges` and `removeWordRanges` only for those human deletions.

```json
{
  "startUtteranceIndex": 125,
  "startWordIndex": 3,
  "endUtteranceIndex": 125,
  "endWordIndex": 7,
  "reason": "Abandoned false start repeated correctly immediately afterward"
}
```

The hook is optional, contains one to three consecutive source utterances, and must start at least five seconds into the pause-cleaned body. If it does not, suppress it rather than duplicating the opening. Human deletion remains authoritative; a deleted hook must be suppressed.

## Subtitle corrections

Corrections fix confirmed ASR display errors and do not modify audio:

```json
{
  "utteranceIndex": 127,
  "startWordIndex": 12,
  "endWordIndex": 13,
  "replacement": "Correct product name",
  "reason": "The surrounding discussion identifies this product unambiguously"
}
```

Never use global string replacement for names or technical terms.
