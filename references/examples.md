# Examples

The skill repository intentionally contains no media, audio, subtitle, transcript, or private production fixture.

## Transcribe a local video

The project has one transcription path: local SenseVoice.

```bash
python -m pipeline.transcribe ./input.mp4 --job auto
```

Expected artifact shape:

```text
jobs/<batch-id>/
├── manifest.json
├── transcript.json
├── semantic-source.json
└── 语义审阅稿.md
```

After the agent writes `semantic-plan.json`:

```bash
node <skill-root>/scripts/newcut.mjs render \
  --video ./input.mp4 \
  --transcript ./output/job-001/semantic-source.json \
  --plan ./output/job-001/semantic-plan.json \
  --output ./output/job-001/clips
```

Expected render shape:

```text
output/job-001/clips/
├── 01_viewpoint-title.mp4
├── subtitles/
│   └── 01_viewpoint-title.ass
├── edit-plans.json
└── resolved-clips.json
```
