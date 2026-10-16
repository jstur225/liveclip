# liveclip

liveclip 把沙龙、直播和长视频加工成可审阅、可追溯的短视频批次。流程覆盖素材登记、转录、纠错、选题、标题、高光、飞书人工审核、字幕终稿、渲染、封面和结果回写。

项目以 `jobs/<batch-id>/manifest.json` 为机器状态唯一真源，以飞书人工标题、“视频号短标题”、“视频号视频描述”、字幕、账号和选题状态为内容唯一真源。

## 从这里开始

- 完整业务与质量规范：[docs/LIVECLIP_WORKFLOW.md](docs/LIVECLIP_WORKFLOW.md)
- Hermes 执行说明：[HERMES.md](HERMES.md)
- 飞书审核台配置：[docs/feishu-setup.md](docs/feishu-setup.md)
- 项目内部 Agent 规则：[CLAUDE.md](CLAUDE.md)

统一入口：

```text
python -m pipeline.workflow ingest --source <本地素材路径> --origin <消息元数据>
python -m pipeline.workflow next --job <batch-id> --json
```

项目不包含 Hermes 安装、飞书机器人部署、事件订阅、Webhook 或系统服务配置。

## 开发校验

核心依赖在 `requirements.txt`，测试依赖在 `requirements-dev.txt`，封面抠图独立环境使用 `requirements-cover.txt`。

```text
python -m pytest -q
python -m pipeline.workflow preflight --json
node scripts/newcut.mjs doctor
node scripts/validate-public.mjs
```

## License

MIT（见 `LICENSE`）。
