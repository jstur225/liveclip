# 用 Codex 图生图做封面

在项目根目录的 `.env.local` 设置 `COVER_IMAGE_BACKEND=codex`。切回原接口时改为 `COVER_IMAGE_BACKEND=fluxport`。未配置时默认使用 FluxPort。单次覆盖可以在运行封面方案 `apply` 的进程中设置 `LIVECLIP_COVER_IMAGE_BACKEND`。

正式批次在 `apply`、手工批次在 `manual-prepare --apply` 时固定生图方式和运行器。续跑只用任务自己的 `runtimeScript`。旧任务不会自动换接口或重做。两种方案共用原来的老师素材库、版式审核、视觉质检、三次尝试上限、JPG 导出和回写流程。独立审核仍需原有 Hermes 环境。

## 独立设计与审美审核

新任务默认启用。需要沿用旧版审核时，在新任务的 `prepare` 或手工批次的 `manual-prepare` 前设置 `$env:LIVECLIP_COVER_DESIGN_REVIEW = "0"`。手工预览和 `--apply` 应保留相同设置。已冻结的生产任务按各条目的 `designReviewVersion` 执行。已完成批次的替换图通过回读验证后，后续查重优先使用修订目录中与记录及哈希匹配的母版。

策划按本期内容、人物和场景独立设计，在自由描述中写出具体的标题与信息层级。审稿检查这些处理能否落实到画面，无卡版式不加卡片。成图审核同时查看手机缩略图、同批作品和至多三张同账号、不同记录的近期终稿。往期图仅用于审核查重，不作为生图参考。四项实图证据记录在 `designEvidence`。明显套版或设计粗糙会按原版式审核流程退回，保留原重试次数和最终人工处理机制。

## 自动生成

执行控制器返回的 `runnerCommand` 即可。Codex 方案使用已登录 ChatGPT 的本机 Codex CLI，把去除 EXIF 的人像和辅助图按顺序附给一次独立的 Codex 会话，使用内置图片工具。照片和提示词会发送给 Codex，并使用当前账号的额度。无需 FluxPort 密钥。

在执行生产任务的 Windows 账户下用 `codex login status` 检查 ChatGPT 登录，用 `codex features list` 检查 `image_generation`。生成时只读本次会话目录中唯一的 PNG。若中断，重新执行同一条命令只尝试恢复原会话结果。查不到完整结果时查阅该条的 `codex-N.jsonl` 和状态中的 `lastError`，不要删除记录或重新提交。不会自动切换到 FluxPort。

## 直接在当前 Codex 对话中生成

可对尚未开始的条目直接说“这张用当前对话的图生图做”。由 Codex 执行以下步骤，用户无需搬运图片。手工批次仍需先按原流程完成正文快照。

1. 从任务读取 `runtimeScript`，确认 `imageBackend` 为 `codex`。将控制器命令中的 `run` 换成 `prepare`，保留 `--task` 和 `--state`，加 `--index N`。重复准备会返回同一个请求。
2. 按顺序用 `view_image` 查看返回的 `referenced_image_paths`。第一张是人物身份参考，其余是辅助参考。将这些路径与返回的完整 `prompt` 交给内置 `image_gen`，生成一张 3:4 竖版 PNG。仅使用本次工具的实际输出。
3. 用同一运行器执行 `import --task <任务> --state <状态> --index N --request-id <返回的requestId> --image <生成的PNG绝对路径>`。导入只进入待审核状态。批内全部出图后逐张检查身份、四肢、文字、版式和底部安全区，按原流程运行 `record-qa`。

同一尝试只能选择自动或对话方式之一。视觉失败按原规则记录原因并改写完整提示词，再开始下一次尝试。禁止使用上一张生成图替代老师原始写真。
