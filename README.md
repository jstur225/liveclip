# liveclip

liveclip 把沙龙、直播和长视频加工成可审阅、可追溯的短视频批次。流程覆盖素材登记、转录、纠错、选题、标题、高光、飞书人工审核、字幕终稿、渲染、封面和结果回写。

项目以 `jobs/<batch-id>/manifest.json` 为机器状态唯一真源，以飞书人工标题、“视频号短标题”、“视频号视频描述”、字幕、账号和选题状态为内容唯一真源。

## 从这里开始

- 完整业务与质量规范：[docs/LIVECLIP_WORKFLOW.md](docs/LIVECLIP_WORKFLOW.md)
- AI 口播＋动态字幕新生产方向（挂起）：[docs/AI_KINETIC_VIDEO_BACKLOG.md](docs/AI_KINETIC_VIDEO_BACKLOG.md)
- Hermes 执行说明：[HERMES.md](HERMES.md)
- 飞书审核台配置：[docs/feishu-setup.md](docs/feishu-setup.md)
- 项目内部 Agent 规则：[CLAUDE.md](CLAUDE.md)

统一入口：

```text
.\liveclip.ps1 ingest --source <本地素材路径> --ip <陈安逸老师|红莲老师|菲一老师> --origin <消息元数据>
.\liveclip.ps1 next --job <batch-id> --json
```

项目不包含 Hermes 安装、飞书机器人部署、事件订阅、Webhook 或系统服务配置。

## 从仓库恢复

仓库使用 Git LFS 保存字体和批准写真。克隆后必须恢复 LFS 对象，再建立固定的 Python 3.11 环境：

```text
git lfs install
git lfs pull
py -3.11 -m venv .venv-sensevoice
.\.venv-sensevoice\Scripts\python.exe -m pip install -r requirements-dev.txt
```

随后按 `.env.example` 重建本机 `.env`，恢复 `ffmpeg/bin/ffmpeg.exe` 与 `ffprobe.exe`、三个预检列出的 ModelScope 本地模型，以及 `HERMES_HOME/skills/creative/xingzuo-cover`。模型和凭据不进 Git，缺失时主流程会 fail-closed，不会自动下载或静默切换。

恢复完成后依次运行：

```text
.\liveclip.ps1 preflight --json
.\.venv-sensevoice\Scripts\python.exe -m pytest -q
.\.venv-sensevoice\Scripts\python.exe scripts/repository_audit.py --json
```

## 开发校验

核心依赖在 `requirements.txt`，测试依赖在 `requirements-dev.txt`，封面抠图独立环境使用 `requirements-cover.txt`。

```text
.\.venv-sensevoice\Scripts\python.exe -m pytest -q
.\liveclip.ps1 preflight --json
node scripts/newcut.mjs doctor
node scripts/validate-public.mjs
```

## License

MIT（见 `LICENSE`）。
