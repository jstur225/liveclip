# liveclip

liveclip 把沙龙、直播和长视频加工成可审阅、可追溯的短视频批次。流程覆盖素材登记、转录、纠错、选题、标题、高光、飞书人工审核、字幕终稿、渲染、封面和结果回写。

项目以 `jobs/<batch-id>/manifest.json` 为机器状态唯一真源，以飞书人工标题、“视频号短标题”、“视频号视频描述”、字幕、账号和选题状态为内容唯一真源。

## 从这里开始

- [生产和开发分支、回退点与本地任务目录](docs/BRANCHES.md)
- [V3 快速选题与分轮主编](docs/V3_FAST.md) 需显式启用，原批次沿用登记版本。

- 完整业务与质量规范：[docs/LIVECLIP_WORKFLOW.md](docs/LIVECLIP_WORKFLOW.md)
- 正式V2（新素材默认，先上传草稿再人工审阅）：[docs/FORMAL_V2_TEST.md](docs/FORMAL_V2_TEST.md)
- AI 口播＋动态字幕新生产方向（挂起）：[docs/AI_KINETIC_VIDEO_BACKLOG.md](docs/AI_KINETIC_VIDEO_BACKLOG.md)
- Hermes 执行说明：[HERMES.md](HERMES.md)
- Hermes技能维护与单向同步：[references/hermes-liveclip-workflow/README.md](references/hermes-liveclip-workflow/README.md)
- 飞书审核台配置：[docs/feishu-setup.md](docs/feishu-setup.md)
- 项目内部 Agent 规则：[CLAUDE.md](CLAUDE.md)

统一入口：

```text
.\liveclip.ps1 ingest --source <本地素材路径> --ip <陈安逸老师|红莲老师|菲一老师> --origin <消息元数据>
.\liveclip.ps1 next --job <batch-id> --json
```

项目不包含 Hermes 安装、飞书机器人部署、事件订阅、Webhook 或系统服务配置。

分组制作或重渲染已审核记录，使用 `prepare-render --job <素材批次> --record-id <记录1> --record-id <记录2> --request-id <本次指令编号> --subtitles-approved --json`。每次返回独立制作任务；不重置原批次或弃选其他记录。任务查询、取消和恢复见 [Hermes 分组制作入口](HERMES.md#分组制作与重新渲染统一入口)。

## 双机 Git 同步

主力开发机工作目录为 `D:\ai\liveclip`，当前使用本地 `master` 跟踪 `github/master`，正式版本以远端 `master` 为准。`codex/reproducible-baseline` 保留为接轨时的基线分支；`archive/pre-baseline-c8cbb71` 保留旧远端快照，两者均不是日常操作入口。

本机 Git 已在仓库级配置专用 SSH 身份 `C:\Users\Win11\.ssh\liveclip_deploy`、默认推送远端 `github`、`push.default=simple` 和 `pull.ff=only`。无需为每次命令设置 `GIT_SSH_COMMAND`，从项目根目录执行：

```text
git status --short --branch
git pull
# 开发、检查并提交本轮修改后
git push
```

`git pull` 只接受快进；若两端分叉会停止，不自动合并或 rebase。出现此类情况时先检查双方提交，不强制覆盖。独立改造可从最新 `master` 创建 `codex/` 分支，验收后再合入正式分支。

上述 Git 配置与私钥仅属于主力机，不提交、不复制到另一台电脑。GitHub 管理机继续使用它自己的 HTTPS 凭据和本地 `master`，从其现有远端拉取最新版本；不要在两台电脑上并行直接修改正式分支，也不要让网盘同步活动中的 `.git`。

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
