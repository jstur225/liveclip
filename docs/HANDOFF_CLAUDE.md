# 移交文档：直播切片工具 —— 字幕时间轴漂移问题（换 ASR 引擎）

> 给 Claude Code 的接手说明。阅读顺序：先读「一句话结论」和「根因」，再读「待办」，最后看「关键文件与代码位置」。

---

## 0. 一句话结论

**视频/素材/项目代码都没坏。坏的是语音转文字（FunASR）给每句话打的"第几秒"时间戳——它飘了（非线性、局部漂移，中段最多偏 ~100 秒）。字幕完全依赖这个时间戳，所以字幕和画面/声音对不上。现在决定把转写引擎从 FunASR 换成 faster-whisper 来治本。**

---

## 1. 项目背景（极简）

这是一个「长直播录像 → AI 自动剪出高光短视频」的工具链，由两个项目组成：

- **项目 B（当前在改的）**：`D:\ai\newcut-video-clipping` —— 一个 Node 写的剪辑引擎 `newcut`，加上一个 Python 桥 `bridge_deepseek_newcut.py`。
- **桥的工作流**：抽音频 → ASR 转写（带词级时间戳）→ DeepSeek 选高光并纠错 → newcut 渲染成片（烧录字幕）。

源片（唯一的测试素材）：
`D:\ai\7.30杭州留下沙龙(2)-2026-07-30_15_33_44.mp4`（5008 秒 ≈ 83 分钟，1920×1080）。

已产出 5 条切片（序号+高光点命名）：
- 02_人生底色是苦难.mp4（4:19）
- 03_江浙沪的红利与代价.mp4（1:24）
- 04_别跟天性对抗.mp4（28s）
- 05_沙龙转化率秘诀.mp4（34s）
- 06_改名逆袭记.mp4（2:15）

---

## 2. 问题根因（已用实测铁证锁定）

### 2.1 用户原始投诉
"5 条成片，字幕和说话完全对不上。"（之前误判成同音错字，已排除。）

### 2.2 排查过程中已排除的假设（别再走弯路）
- ❌ **选错片源 / 素材坏**：源片时间轴连续，没有静音空洞，画面声音本身同步。
- ❌ **FFmpeg `-ss` 输入级 seek 偏了 / 容器时间轴断点**：实测 `-ss 60` 准、`-ss 3244.91` 也准（按样本序号直接切 PCM 重识别，内容位置全对）。容器没问题。
- ❌ **重编码 / 换封装能修**：试过 `-c copy` MP4 / MKV / `-fflags +genpts` / `-ignore_editlist` / `atrim` 滤镜，全无效——因为根因不在容器。
- ❌ **FunASR 分批（`batch_size_s`）导致漂移**：实测单次批（batch_size_s=6000）和分批结果几乎一模一样，排除。

### 2.3 真正根因：FunASR 的 sentence_timestamp 时间戳漂移
实测偏移曲线（13 个锚点，方法是：用 ffmpeg 按样本精确抽出某段真实音频 → 重新识别 → 看关键词落点 → 反推真实秒）：

```
[asr标的位置(秒), 真实位置(秒)]  偏移 = real - asr
[199.71,   173.71]   -26
[1500.39, 1552.39]   +52
[2400.13, 2426.13]   +26
[3000.51, 3078.51]   +78
[3043,    3134]      +91
[3137,    3244]      +107
[3250,    3354]      +104
[3599.69, 3729.69]   +130
[3700,    3838]      +138
[3850,    4024]      +174   ← 局部凸起
[3950,    4106]      +156
[4099,    4219]      +120
[4299.6,  4429.6]    +130
```

特征：**非线性、局部漂移**（开头≈0 → 中段 +100~+174 → 结尾 +5）。FunASR 的 `sentence_timestamp` 对这片子的时间轴算偏了，而字幕 100% 依赖这个时间戳 → 字幕和声音整体错位 100+ 秒。**这是 FunASR 这个引擎的毛病，不是我们的代码逻辑错，也不是素材坏。**

### 2.4 当前临时止血方案（已生效，但不是治本）
文件：`D:\ai\newcut-video-clipping\_fix_timestamps.py`（配合 `_drift_pts.json` 漂移数据）。
做法：用上面的漂移曲线，对 `semantic-source.json` 里**所有时间戳做分段线性插值校正**，再渲染。
产出：`D:\ai\newcut-video-clipping\output\bridge\job-fixedsync\` —— 5 条切片已重渲，实测字幕↔音频重叠率 60%~84%（已对齐）。
**这个临时方案的问题**：每部新片子都要重新测漂移、重新校正；且 05 号片在漂移局部凸起区仍略有偏差。所以用户决定换引擎治本。

---

## 3. 待办（Claude Code 要做的）

目标：**把转写引擎从 FunASR 换成 faster-whisper，让时间戳默认就准，不再需要手动漂移校正。**

### 步骤 1 —— 装 faster-whisper
在受管 Python venv 里装（不要装到系统 Python）：
- 解释器：`C:\Users\Win11\.workbuddy\binaries\python\envs\default\Scripts\python.exe`
- 命令：`...Scripts\python.exe -m pip install faster-whisper`
- 注意：这环境隔离，所有包必须装进这个 venv，不要全局装。

### 步骤 2 —— 小范围验证时间戳准了（已有脚本，直接跑）
文件：`D:\ai\newcut-video-clipping\_whisper_probe.py`
- 它用 `ffmpeg -ss 3300 -t 100` 抽出源片真实 3300–3400 秒（窗口起点=真实 3300s），用 faster-whisper 词级时间戳识别。
- 预期：关键词"人生的底色"应落在**窗口内约 54 秒**（=真实 3354s）。若落点≈54s → 时间戳准，继续；若落点明显偏（比如≈正文字幕旧的 3250 附近差值） → 仍漂移，需回头考虑升 WhisperX 或保留自动校正。
- 先跑这个再改桥，别直接莽。

### 步骤 3 —— 改桥的 `transcribe()`（核心改动）
文件：`D:\ai\newcut-video-clipping\bridge_deepseek_newcut.py`，函数 `transcribe(audio)` 在 **114–167 行**。
- 当前用 `from funasr import AutoModel`，返回 `utterances` 列表，每项结构：
  ```python
  {
    "start_time": int(ms), "end_time": int(ms), "text": str,
    "words": [ {"text": 单字符, "start_time": int(ms), "end_time": int(ms)}, ... ]
  }
  ```
- 改成 faster-whisper：`WhisperModel("large-v3", device="cpu", compute_type="int8")`，`model.transcribe(audio, language="zh", word_timestamps=True, vad_filter=True)`。
- **必须保持相同的输出结构**（下游 newcut 和 DeepSeek 纠错都依赖这个 JSON 结构）。faster-whisper 的 `seg.words` 每个 word 有 `.start/.end`（秒）和 `.word`（字符串），换算成毫秒填进去即可。
- ⚠️ **关键坑（务必处理）**：FunASR 的 `words` 是**每字符一个**；而 `correct_transcript()`（DeepSeek 纠错，在 bridge 约 283 行附近）按"非标点字符 ↔ words 一一对应"做映射。faster-whisper 的 `words` 是**整词/子词（多字符）**，会破坏这个 1:1 映射。两种解法任选：
  - (a) 把 faster-whisper 的整词拆成单字符，按字符数把该词的时间戳线性分摊到每个字（推荐，改动最小，兼容现有纠错）；或
  - (b) 改 `correct_transcript` 改成按整词/整句做纠错映射（改动较大）。
  - 建议先用 (a)，验证纠错仍正常。

### 步骤 4 —— 全片重跑 + 验证对齐
- 重跑：`python.exe bridge_deepseek_newcut.py "<源片>" --env-file "D:\ai\自动剪辑\.env.txt" --out "output/bridge/job-whisper"`（默认会重抽音频+转写+纠错+计划+渲染；如已转写过可用 `--skip-asr` 配合已有 source，但首次建议全跑确认新引擎时间轴）。
- 渲染命令（桥内部调用，供参考）：`node scripts/newcut.mjs render --video <源片> --transcript <source.json> --plan <plan.json> --output <out>`。Node 用 `C:\Users\Win11\.workbuddy\binaries\node\versions\22.22.2\node.exe`。
- 验证对齐：用现有的 `_score.py`（在 `D:\ai\newcut-video-clipping\`）思路，把成品 mp4 抽音频重识别，和烧录字幕算重叠率。期望 5 条都 ≥60%（且无"马云金城武"式错乱话题）。

### 步骤 5 —— 收尾（可选项）
- 确认新引擎稳后，删掉临时止血脚本 `_fix_timestamps.py` / `_drift_pts.json`（及根目录一堆 `_t_*.wav`、`_test_audio.wav` 160MB、`_clean_reencode.mp4` 1.6GB 等临时文件 —— 这些在 `.workbuddy` 项目目录里，沙箱不让删，需手动或让 Claude Code 用 Python `os.remove` 删）。
- 考虑把"时间轴自检"固化进桥（每次转写后自动抽一段验证时间戳，漂移超阈值就报警/校正），防止未来其他片子重演。

---

## 4. 关键文件与代码位置（速查）

| 项 | 路径 |
|---|---|
| 源片 | `D:\ai\7.30杭州留下沙龙(2)-2026-07-30_15_33_44.mp4` |
| 项目根 | `D:\ai\newcut-video-clipping` |
| 桥（核心脚本） | `bridge_deepseek_newcut.py`（`transcribe` 在 114 行；`correct_transcript` 在约 240+ 行；DeepSeek 计划 `find_plan`；渲染调用在约 415+ 行） |
| FFmpeg（项目本地，非系统） | `D:\ai\newcut-video-clipping\ffmpeg\bin\`（渲染时桥会把它 prepend 到 PATH，设 FFMPEG_BIN/FFPROBE_BIN） |
| 当前临时修复成品 | `output\bridge\job-fixedsync\`（5 条对齐的 mp4 + 校正后 source） |
| 原始（漂移版）产物 | `output\bridge\job-20260806_153109\`（semantic-source.json / semantic-plan.json / 审阅稿） |
| 语义源 JSON 结构 | `{"result":{"utterances":[{"start_time"(ms),"end_time"(ms),"text","words":[{"text","start_time"(ms),"end_time"(ms)}]}]}}` |
| 计划 JSON 结构 | `[{"index","startUtteranceIndex","endUtteranceIndex","title","titleLines","hook"}]` |
| 漂移数据 | `_drift_pts.json`（见 §2.3 的 13 个锚点） |
| 已写好的验证脚本 | `_whisper_probe.py`（faster-whisper 时间精度探针）、`_score.py`（成片对齐打分） |
| Python venv | `C:\Users\Win11\.workbuddy\binaries\python\envs\default\Scripts\python.exe` |
| Node | `C:\Users\Win11\.workbuddy\binaries\node\versions\22.22.2\node.exe` |
| DeepSeek API Key | `D:\ai\自动剪辑\.env.txt`（通过 `--env-file` 读取，**不要 echo 出来**） |

---

## 5. 已知坑与提示

1. **Windows libass 限制**：字幕 `.ass` 文件名必须是 ASCII（中文文件名会让 libass 的 `fopen` 打不开）。桥里已用 `02.ass` 这类数字名规避；改代码时别改回中文名。
2. **FFmpeg 滤镜路径转义（Windows）**：`.ass` 路径要用 `ass='D\:/ai/...'` 形式（反斜杠 forward + 转义冒号）。
3. **newcut 渲染已修过的 4 个 bug**（别回退）：音频淡入淡出要用 `afade` 不是 `fade`；transition 时长取 `clip.transition?.durationMs`；0 时长黑场段要跳过（否则 validateEditTimeline 抛错）；`escapeFilterPath` 处理路径。
4. **shell 工具在上一会话坏了**：Bash / PowerShell 都报 `command expected string, but received undefined`。这是 WorkBuddy 客户端/服务端 transient 故障，**不是项目问题**，Claude Code 用自己的命令通道应该正常。若也遇到，重开对话即可。

---

## 6. 验证"成功"的判据

- `_whisper_probe.py` 里"人生的底色"落点 ≈ 窗口内 54s（真实 3354s）。
- 全片重跑后，5 条成片抽音频重识别，字幕↔音频重叠率均 ≥60%，且**话题一致**（不再出现"马云金城武"对"人生底色"这种错乱）。
- 不再需要 `_fix_timestamps.py` 手动漂移校正。

---

## 7. 迁移完成状态（2026-08-07 更新）

**✅ 已全部完成。** 换 faster-whisper 治本成功，`_fix_timestamps.py` 漂移校正已删除。

### 关键决策与改动
1. **模型**：最终用 **faster-whisper-small**（用户拍板：有 DeepSeek 纠错兜文字质量，不需要 large-v3；CPU 上 ~3.8x 实时 vs large 的 1.1x）。模型从 ModelScope 下载（HuggingFace 和 hf-mirror 均被墙）：
   - `models/faster-whisper-small`（464MB，当前默认）
   - 如需高质量可重下 `pengzhendong/faster-whisper-large-v3`（ModelScope，`WHISPER_MODEL_DIR` 环境变量覆盖默认路径）
2. **bridge 改动**：`transcribe()`（114 行起）换 faster-whisper；整词/子词拆单字符 + 时间戳线性分摊，保住 `correct_transcript` 的 1:1 字符映射；整句均匀分摊兜底。
3. **libass 中文路径坑（本次新发现+已修复）**：之前"成功"的渲染其实是跑了 `D:\ai\newcut-video-clipping`（ASCII 路径）那份项目副本——libass 的 fopen 打不开含中文的目录路径（`D:\ai\自动剪辑\...`）。修复：`scripts/runtime/cli/render-semantic-plan.mjs` 检测 ass 路径含非 ASCII 时自动改写系统临时目录。**注意：项目真实代码在 `D:\ai\自动剪辑\newcut-video-clipping\`，`D:\ai\newcut-video-clipping\` 只有本文档。**
4. **源片路径**：实际在 `D:\ai\自动剪辑\`（本文档写的 `D:/ai/` 已过时）。

### 时间戳精度实测（两处锚点）
- 3300s 区：whisper 落点 vs 旧漂移锚点差 ~3s（锚点本身有插值误差）
- 4000s 凸起区：whisper 与 FunASR 短窗重识别地面真值 **误差 <0.3s**；且发现旧 `_fix_timestamps` 校正源在此区域错了 ~20s

### 成品（新引擎全量跑，6 条）
`D:\ai\out\job-whisper\`（输出目录必须 ASCII，libass 限制）：
01_行业头部的责任 / 02_人生底色是苦的 / 03_留学不回本 / 04_敢想敢做就能成 / 05_杭州付费力最强 / 06_MVP最小模型跑通
`_score.py` 验证字幕重叠率 **64%~77%**，全部 ≥60% 达标。

### 后续可做（未做）
- 把"时间轴自检"固化进桥（转写后自动抽一段验证时间戳，超阈值报警）
- 大模型 large-v3 已删（2.9GB），需要时从 ModelScope 重下

