# LiveClip GitHub 接轨前只读排查任务书

> 历史任务书，已于 2026-10-30 完成。下文保留接轨前的事实与当时的排查约束，不是当前操作指令，也不应重新执行。当前状态以 [README](../README.md) 的“双机 Git 同步”及 [项目日志](../PROJECT_LOG.md) 置顶说明为准。

接轨结果：主力机已使用专用可写 Deploy Key 连通私人仓库 `jstur225/liveclip`；正式分支为 `master`，本机已对齐并跟踪 `github/master`。旧远端快照 `c8cbb71` 保留在 `archive/pre-baseline-c8cbb71`。本机的 SSH、upstream 与推拉策略属于本地 Git 配置，不会随 clone 自动复制。

原交接要求：将本文交给另一台电脑上的 Claude，当时仅允许读取和诊断，不允许改变本地仓库或 GitHub 仓库状态。

## 1. 背景和目标

LiveClip 目前在两台 Windows 电脑上：

- 主力开发机：当前完整生产版本在这里，但这台电脑不登录、也不保存用户的 GitHub 账号密码、PAT、浏览器会话或个人 SSH Key。
- GitHub 电脑：已经登录用户自己的 GitHub，且过去已经向一个现有私人项目推送过 LiveClip 相关内容。

当时的目标是在不丢失任一电脑独有提交的前提下，把主力开发机的正式基线接入现有私人项目；当时尚未生成或配置 Deploy Key。实际接轨已完成旧快照归档与新基线发布，详见本文顶部的完成说明。

## 2. 排查开始时的主力开发机状态（历史快照）

- 项目路径：`D:\ai\liveclip`
- 当前分支：`codex/reproducible-baseline`
- 功能基线提交：`57db4c2f9a2e5866a933335977cbfa6a5fbdde0c`
- 原 `master`：`5dd8e89`
- 基线提交说明：`baseline: 固化可恢复的 LiveClip 生产版本`
- 工作树在基线提交后为干净状态。
- 仓库审计：通过；195 个路径被跟踪，0 项工作树变化，0 个核心文件遗漏。
- 测试：`337 passed`
- 生产预检：通过。
- Git LFS：40 个对象，约 184.4 MiB，`git lfs fsck` 通过。
- 主力开发机当前没有配置 Git remote。
- 字体、36 张批准写真和 1 张菲一贴片使用 Git LFS。
- `.env`、登录二维码、批次产物、历史审计导出、模型缓存、FFmpeg、Python 环境和本机第三方 Skill 不进入 Git。
- 仓库包含老师写真和内部群路由配置，因此远端必须保持 Private。

## 3. 本轮绝对禁止

在完成排查并把结果交回主力开发机前，不得执行以下操作：

- 不得 `git push`、`git pull`、`git merge`、`git rebase` 或创建 PR。
- 不得使用 `--force`、`--force-with-lease`、`reset --hard` 或删除分支、标签、remote。
- 不得提交、暂存、清理或修改任何文件。
- 不得创建、添加或修改 Deploy Key、PAT、SSH Key、GitHub App。
- 不得修改默认分支、分支保护、Rulesets、仓库可见性或 Git LFS 设置。
- 不得输出 `.env`、Token、Cookie、私钥、授权头或 GitHub 登录信息。
- 不得因为仓库名称相似就假设两边同源。

如果当前工作树不是干净的，只报告，不要自行处理。

## 4. 在 GitHub 电脑上定位正确仓库

先进入过去实际执行过 LiveClip 推送的本地仓库目录。不要在新目录重新 clone，也不要只根据文件夹名称判断。

运行以下只读命令：

```powershell
git rev-parse --show-toplevel
git status --short --branch
git remote -v
git config --get remote.origin.url
git branch -avv
git tag --list
git log --graph --decorate --oneline --all -n 80
git rev-parse HEAD
git show -s --format=fuller HEAD
git ls-remote --heads --tags origin
```

若任一命令失败，记录命令、退出码和完整错误，不要尝试修复。

## 5. 判断是否与主力机历史同源

检查 GitHub 电脑的对象库里是否已经存在主力机的旧提交或新基线提交：

```powershell
git cat-file -t 5dd8e89
git cat-file -t 57db4c2
```

预期说明：

- 找到 `5dd8e89`：通常说明两边至少共享旧历史，但仍要报告当前分支相对它的 ahead/behind 情况。
- 找到 `57db4c2`：说明新基线可能已经通过其他方式进入该仓库，需要查明在哪个 ref 上。
- 两个都找不到：不能直接判定完全无关；只报告结果，等待后续通过 bundle/fetch 做正式比较。

如果存在 `5dd8e89`，再运行：

```powershell
git branch -a --contains 5dd8e89
git rev-list --left-right --count 5dd8e89...HEAD
git merge-base 5dd8e89 HEAD
```

如果存在 `57db4c2`，再运行：

```powershell
git branch -a --contains 57db4c2
git rev-list --left-right --count 57db4c2...HEAD
git merge-base 57db4c2 HEAD
```

## 6. Git LFS 和仓库健康检查

运行：

```powershell
git lfs version
git lfs env
git lfs ls-files -s
git lfs fsck
git count-objects -vH
git fsck --full --no-dangling
```

只报告结果。不要执行 `git lfs fetch --all`、`git lfs prune`、`git gc` 或任何上传操作。

## 7. 在 GitHub 网页上只读确认

使用已经登录 GitHub 的浏览器查看该私人项目，仅记录以下信息，不修改设置：

1. 仓库的 SSH 地址，例如 `git@github.com:OWNER/REPO.git`。
2. 仓库是否确实为 Private。
3. 当前默认分支名称。
4. 默认分支最新提交短哈希和提交标题。
5. 是否存在 Branch protection rules 或 Rulesets；若有，概括适用分支和是否禁止直接推送。
6. `Settings → Deploy keys` 是否可见，以及当前是否已有 Deploy Key。不要新增或删除。
7. Git LFS 用量页面是否显示异常、超额或被阻断。

不得截图或复制任何包含账号隐私、账单信息、Token 或密钥的页面内容。

## 8. 必须回答的问题

请按以下编号给出明确答案：

1. 正确的 GitHub SSH 仓库地址是什么？
2. 本地 `origin` 是否指向该地址？fetch/push 地址是否一致？
3. GitHub 仓库是否为 Private？默认分支是什么？
4. GitHub 默认分支和 GitHub 电脑本地 HEAD 各自是什么提交？
5. GitHub 电脑工作树是否干净？是否有未提交、未暂存或未跟踪文件？
6. 是否存在尚未推送的本地提交？各分支 ahead/behind 情况是什么？
7. 是否找到 `5dd8e89`？若找到，它与当前 HEAD 的 merge-base 和左右提交数是什么？
8. 是否找到 `57db4c2`？若找到，它位于哪些分支或标签？
9. Git LFS 是否安装并健康？现有仓库有多少 LFS 文件或对象？
10. 是否存在分支保护或 Ruleset，会不会阻止 Deploy Key 直接推送默认分支？
11. 当前是否已有 Deploy Key？是否允许后续添加一把新的、仅属于 LiveClip 的可写 Deploy Key？
12. 是否发现仓库损坏、LFS 缺失、remote 异常、历史分叉或其他风险？

## 9. 回传格式

请严格使用以下结构，方便主力开发机继续判断：

```text
【仓库身份】
本地路径：
SSH URL：
Private：是/否
默认分支：

【工作树与分支】
status 摘要：
本地 HEAD：
远端默认分支 HEAD：
未推送提交：
分支 ahead/behind：

【历史关系】
5dd8e89 是否存在：
与 HEAD 的 merge-base：
与 HEAD 的左右提交数：
57db4c2 是否存在：
所在 refs：

【Git LFS】
版本：
fsck：
LFS 文件/对象概况：

【GitHub 设置】
分支保护/Ruleset：
现有 Deploy Keys：
是否可新增可写 Deploy Key：

【风险与错误】
逐项列出；没有则写“无”。

【建议的下一步】
只能提出建议，不得实际执行。
```

可以附上上述 Git 命令输出，但必须先确认其中不含凭据、私钥、Token、Cookie、授权头或 `.env` 内容。

## 10. 后续决策原则

收到排查结果后，由主力开发机决定：

- 同源且远端没有独有提交：把基线推到新分支，验证后再通过快进或 PR 接入默认分支。
- 同源但双方都有独有提交：先 fetch 到隔离分支，审查差异后合并；禁止强推。
- 历史不同源：通过完整 Git bundle 把主力机历史导入独立 ref，再制定迁移或合并方案；禁止覆盖现有默认分支。
- GitHub 电脑存在脏工作树或未推送提交：先由用户确认如何保存，再进行任何接轨。
- Deploy Key 或分支规则不允许直接推送：保留主力机无个人账号登录原则，改用 GitHub 电脑中转或 PR 流程。

当前任务到“输出排查报告”为止，不执行后续动作。
