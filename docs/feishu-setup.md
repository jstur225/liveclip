# 飞书多维表格接入指南（一次性配置，约 10 分钟）

选题审核台 = 飞书多维表格（Bitable）。流水线把 ~20 个选题写入表格，
人工在表格里把想要的选题「状态」改成「选中」，流水线读回勾选结果。

需要**你手动创建**：飞书开放平台应用（拿 App ID / App Secret）。
创建后把凭据填进 `D:\ai\liveclip\.env`（只进 .env，不要贴进对话）。

---

## 第 1 步：创建企业自建应用

1. 打开飞书开放平台：<https://open.feishu.cn> → 右上角「开发者后台」→「创建企业自建应用」
2. 应用名称随便写，比如「直播切片」，创建完成后进入应用详情页

## 第 2 步：拿凭据

3. 左侧「凭证与基础信息」→ 复制 **App ID** 和 **App Secret**
4. 填进 `.env`：

```
FEISHU_APP_ID=cli_xxxxxx
FEISHU_APP_SECRET=xxxxxx
```

## 第 3 步：开通多维表格权限

5. 左侧「权限管理」→ 搜索「多维表格」，开通以下权限（逐个点「开通」）：
   - `bitable:app`（查看多维表格）
   - `bitable:table:read` / `bitable:table:write`（读写数据表）
   - `bitable:field:read` / `bitable:field:write`（读写字段）
   - `bitable:record:read` / `bitable:record:write`（读写记录）
   - 如果页面权限名不同，按「多维表格前缀 + 读 / 写」对应找

## 第 4 步：发布应用

6. 左侧「版本管理与发布」→「创建版本」→ 填写版本号（如 1.0.0）→「申请发布」
7. 发布需要管理员审核时走审批流；审核通过后应用生效
   （个人/小团队自建应用通常即时生效）

## 第 5 步：建表格并授权给应用（容易漏，403 大多是这个原因）

8. 打开飞书文档 → 新建**多维表格**，命名「直播切片选题库」（任意名称都行）
9. 表格右上角「分享 / 协作」→ 添加协作者 → 搜索**应用名**（不是你的账号！）
   → 选择应用 → 权限选「可编辑」
10. 复制表格 URL：形如
    `https://xxx.feishu.cn/base/<base_token>?table=tblxxx&view=vewxxx`
    取出 `<base_token>`（`/base/` 后到 `?` 前的一段，通常以字母数字混合出现）

## 第 6 步：接线（一条命令）

11. 填 `.env`：

```
FEISHU_BASE_TOKEN=<第 10 步取出的 base_token>
```

12. 运行（自动建「选题表」和全部字段，幂等可重复）：

```
C:/Users/Win11/.workbuddy/binaries/python/envs/default/Scripts/python.exe -m pipeline.feishu_sync init --base-token <base_token>
```

看到 `[init] 完成。表格：https://feishu.cn/base/...` 即接线成功。

---

## 日常使用

- **选题 agent** 完成选题后自动 `push`：20 行写入表格（状态默认「待选」）
- **你**在表格里把想要的选题「状态」改成「选中」（其余可改「弃选」或留待选），
  完成后在对话里回复「选好了」
- **人工选题 agent** `pull` 读回勾选 → 过滤计划 → 剪辑器只渲染选中的

## 常见错误

| 现象 | 原因 | 处理 |
|---|---|---|
| 403 / 99991672 | 应用未发布，或未加为表格协作者 | 查第 4、5 步 |
| 11404 资源不存在 | FEISHU_BASE_TOKEN 不对 | 重新复制 URL 中的 token |
| push 报无权 | 权限未开通或版本未发布 | 查第 3、4 步 |

## 无凭据时的兜底

未配置飞书时流水线其余环节照常跑：
- `push` 只做本地标记（等待状态）
- `pull --review-json <file>` 用本地文件 `[{"index":1,"selected":true}]` 模拟勾选
