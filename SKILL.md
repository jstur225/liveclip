---
name: liveclip
description: 把直播/访谈/长视频切成观点短视频的五环节流水线（转录→纠错→选题→人工勾选→渲染）。完整操作手册见 CLAUDE.md，各环节见 .claude/skills/。
---

# liveclip

五个环节 = 五个 agent（`.claude/agents/`）+ 五个 skill（`.claude/skills/`）：

```
素材 → transcriber 转录 → corrector 纠错 → topic-finder 选题(20) → 飞书表格
     → human-selector 人工勾选(15) → clipper 渲染 → out/
```

- 用户说「切 <视频>」→ 起 transcriber 建 batch
- 用户说「继续 batch <id>」→ 按 manifest 状态机从下一步接管
- 每环节命令形态 / 文件契约 / 硬性规则 / 飞书协议：读 **CLAUDE.md**
- 各环节操作手册：`.claude/skills/{transcribe,correct,topic,feishu-bitable,clip}/SKILL.md`
- 飞书接线（应用创建、协作者、权限）：`docs/feishu-setup.md`

不要沿用本仓库旧版流程（豆包 ASR、`newcut.mjs process`、手工写 plan）——已被新流水线取代。
