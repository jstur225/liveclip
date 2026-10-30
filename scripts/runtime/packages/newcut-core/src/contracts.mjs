export const NEWCUT_PIPELINE_VERSION = 1;

export const JOB_STAGES = Object.freeze([
  "transcribe",
  "select",
  "review",
  "render",
  "qc",
]);

export const JOB_STATUSES = Object.freeze([
  "pending",
  "running",
  "waiting_for_review",
  "completed",
  "failed",
  "cancelled",
]);

export const JOB_ARTIFACTS = Object.freeze({
  sourceInfo: "source-info.json",
  transcript: "transcript.json",
  completeTranscript: "完整转录稿.md",
  semanticSource: "semantic-source.json",
  semanticReview: "语义审阅稿.md",
  selectionBrief: "semantic-selection-brief.json",
  semanticPlan: "semantic-plan.json",
  editPlans: "edit-plans.json",
  resolvedClips: "resolved-clips.json",
  qualityReport: "质检报告.md",
});

function assertInteger(value, label) {
  if (!Number.isInteger(Number(value)) || Number(value) < 0) {
    throw new Error(`${label} 必须是非负整数`);
  }
}

export function titleDisabled(value) {
  const normalized = String(value ?? "").replace(/[\s\u3000]+/g, "");
  return !normalized || normalized.includes("不需要渲染标题");
}

export function validateSemanticPlan(plan) {
  if (!Array.isArray(plan) || !plan.length) throw new Error("语义计划必须是非空数组");
  const indexes = new Set();
  for (const item of plan) {
    assertInteger(item.index, "index");
    if (indexes.has(Number(item.index))) throw new Error(`语义计划包含重复 index：${item.index}`);
    indexes.add(Number(item.index));
    const titleIsDisabled = titleDisabled(item.title);
    if (!titleIsDisabled && !String(item.title || "").trim()) {
      throw new Error(`切片 ${item.index} 缺少 title`);
    }
    assertInteger(item.startUtteranceIndex, `切片 ${item.index} startUtteranceIndex`);
    assertInteger(item.endUtteranceIndex, `切片 ${item.index} endUtteranceIndex`);
    if (Number(item.endUtteranceIndex) < Number(item.startUtteranceIndex)) {
      throw new Error(`切片 ${item.index} 的句段范围倒置`);
    }
    if (!Array.isArray(item.titleLines)
      || (titleIsDisabled ? item.titleLines.length !== 0
        : item.titleLines.length < 1 || item.titleLines.length > 2)) {
      throw new Error(`切片 ${item.index} 必须提供一到两行 titleLines`);
    }
    if (!titleIsDisabled && item.titleLines.some(line => !String(line || "").trim())) {
      throw new Error(`切片 ${item.index} 的 titleLines 包含空行`);
    }
    if (item.hook) {
      assertInteger(item.hook.startUtteranceIndex, `切片 ${item.index} hook.startUtteranceIndex`);
      assertInteger(item.hook.endUtteranceIndex, `切片 ${item.index} hook.endUtteranceIndex`);
      if (
        Number(item.hook.startUtteranceIndex) < Number(item.startUtteranceIndex)
        || Number(item.hook.endUtteranceIndex) > Number(item.endUtteranceIndex)
      ) {
        throw new Error(`切片 ${item.index} 的钩子不在正文范围内`);
      }
      if (
        Number(item.hook.endUtteranceIndex) - Number(item.hook.startUtteranceIndex) + 1 > 3
      ) {
        throw new Error(`切片 ${item.index} 的钩子只能包含连续 1~3 句`);
      }
      const hasExactStart = item.hook.sourceStartMs !== undefined;
      const hasExactEnd = item.hook.sourceEndMs !== undefined;
      if (hasExactStart !== hasExactEnd
        || (hasExactStart && (!Number.isFinite(Number(item.hook.sourceStartMs))
          || !Number.isFinite(Number(item.hook.sourceEndMs))
          || Number(item.hook.sourceEndMs) <= Number(item.hook.sourceStartMs)))) {
        throw new Error(`切片 ${item.index} 的钩子精确时间范围无效`);
      }
    }
    if (item.approvedSubtitles !== undefined) {
      if (!Array.isArray(item.approvedSubtitles) || !item.approvedSubtitles.length) {
        throw new Error(`切片 ${item.index} 的 approvedSubtitles 必须是非空数组`);
      }
      const approvedIndexes = new Set();
      for (const subtitle of item.approvedSubtitles) {
        assertInteger(subtitle.utteranceIndex, `切片 ${item.index} approvedSubtitles.utteranceIndex`);
        const utteranceIndex = Number(subtitle.utteranceIndex);
        if (utteranceIndex < Number(item.startUtteranceIndex)
          || utteranceIndex > Number(item.endUtteranceIndex)) {
          throw new Error(`切片 ${item.index} 的批准字幕 U${utteranceIndex} 超出正文范围`);
        }
        if (approvedIndexes.has(utteranceIndex)) {
          throw new Error(`切片 ${item.index} 的批准字幕包含重复 U${utteranceIndex}`);
        }
        approvedIndexes.add(utteranceIndex);
        if (!Number.isFinite(Number(subtitle.sourceStartMs))
          || !Number.isFinite(Number(subtitle.sourceEndMs))
          || Number(subtitle.sourceEndMs) <= Number(subtitle.sourceStartMs)) {
          throw new Error(`切片 ${item.index} 的批准字幕 U${utteranceIndex} 时间范围无效`);
        }
        if (!String(subtitle.text || "").trim()) {
          throw new Error(`切片 ${item.index} 的批准字幕 U${utteranceIndex} 文字为空`);
        }
        if (subtitle.sourceSpans !== undefined) {
          if (!Array.isArray(subtitle.sourceSpans) || !subtitle.sourceSpans.length) {
            throw new Error(`切片 ${item.index} 的批准字幕 U${utteranceIndex} sourceSpans 为空`);
          }
          let previousEnd = Number(subtitle.sourceStartMs);
          for (const span of subtitle.sourceSpans) {
            const startMs = Number(span.startMs);
            const endMs = Number(span.endMs);
            if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs
              || startMs < Number(subtitle.sourceStartMs)
              || endMs > Number(subtitle.sourceEndMs) || startMs < previousEnd) {
              throw new Error(`切片 ${item.index} 的批准字幕 U${utteranceIndex} sourceSpans 无效`);
            }
            previousEnd = endMs;
          }
        }
      }
    }
    if (item.teacherStickerLayoutFingerprint !== undefined
      && item.subtitles?.positionBand === undefined) {
      throw new Error(`切片 ${item.index} 的老师贴片布局不得移除必选字幕固定带`);
    }
    if (item.subtitles?.positionBand !== undefined) {
      if (!["standard", "raised", "high"].includes(item.subtitles.positionBand)) {
        throw new Error(`切片 ${item.index} 的字幕固定带无效`);
      }
      assertInteger(item.subtitles.marginV, `切片 ${item.index} subtitles.marginV`);
    }
    if (item.teacherSticker !== undefined && item.teacherSticker !== null) {
      const sticker = item.teacherSticker;
      if (!sticker || typeof sticker !== "object" || Array.isArray(sticker)) {
        throw new Error(`切片 ${item.index} 的 teacherSticker 必须是对象`);
      }
      if (sticker.placementMode !== "per-clip-static") {
        throw new Error(`切片 ${item.index} 的老师介绍贴片必须是全程固定布局`);
      }
      if (Number(sticker.positionChanges) !== 0) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片不能包含位置变化`);
      }
      if (!String(sticker.evidenceFingerprint || "").match(/^[a-fA-F0-9]{64}$/)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片缺少本视频独立审核证据指纹`);
      }
      if (!["left", "center", "right"].includes(sticker.subjectPosition)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片缺少有效人物位置判断`);
      }
      if (!["upper", "middle", "unknown"].includes(sticker.faceBand)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片缺少有效人物面部纵向区域`);
      }
      if (sticker.faceClearance !== "clear") {
        throw new Error(`切片 ${item.index} 的老师介绍贴片未确认与脸部保留明显空隙`);
      }
      if (!["standard", "raised", "high"].includes(sticker.subtitleBand)
        || sticker.subtitleFaceClearance !== "clear") {
        throw new Error(`切片 ${item.index} 的字幕没有完成逐视频独立定点`);
      }
      const zones = ["left-middle", "right-middle", "left-lower", "right-lower"];
      if (!zones.includes(sticker.placementZone)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片缺少逐视频固定候选位`);
      }
      const [zoneSide, zoneVertical] = sticker.placementZone.split("-");
      if (sticker.anchor !== `${zoneSide}-middle`
        || sticker.verticalPlacement !== zoneVertical) {
        throw new Error(`切片 ${item.index} 的逐视频固定候选位与实际贴片位置不一致`);
      }
      const allowedAnchors = sticker.subjectPosition === "left"
        ? ["right-middle"]
        : sticker.subjectPosition === "right"
          ? ["left-middle"]
          : ["left-middle", "right-middle"];
      if (!allowedAnchors.includes(sticker.anchor)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片必须固定在本视频人物空侧`);
      }
      const stickerAssetPath = String(sticker.assetPath || "");
      const approvedStickerPath = (
        /^assets\/teacher-stickers\/[A-Za-z0-9._-]+\.png$/.test(stickerAssetPath)
        || /^素材\/[^/]+老师素材\/贴片素材\/[A-Za-z0-9._-]+\.png$/u.test(stickerAssetPath)
      );
      if (!String(sticker.assetId || "").trim() || !approvedStickerPath) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片资源无效`);
      }
      if (!String(sticker.assetSha256 || "").match(/^[a-fA-F0-9]{64}$/)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片哈希无效`);
      }
      for (const field of ["x", "y", "width", "height", "canvasWidth", "canvasHeight"]) {
        assertInteger(sticker[field], `切片 ${item.index} teacherSticker.${field}`);
      }
      if (Number(sticker.width) <= 0 || Number(sticker.height) <= 0
        || Number(sticker.canvasWidth) <= 0 || Number(sticker.canvasHeight) <= 0
        || Number(sticker.x) + Number(sticker.width) > Number(sticker.canvasWidth)
        || Number(sticker.y) + Number(sticker.height) > Number(sticker.canvasHeight)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片越出画布`);
      }
      const subtitleHeight = Math.round(
        Math.min(Number(sticker.canvasWidth), Number(sticker.canvasHeight)) * 110 / 1080,
      );
      const subtitleBottom = Number(sticker.canvasHeight) - Number(sticker.subtitleMarginV);
      const subtitleTop = subtitleBottom - subtitleHeight;
      if (Math.max(Number(sticker.y), subtitleTop)
        < Math.min(Number(sticker.y) + Number(sticker.height), subtitleBottom)) {
        throw new Error(`切片 ${item.index} 的贴片与字幕纵向安全带相交`);
      }
      if (subtitleTop < Number(sticker.y) + Number(sticker.height)) {
        throw new Error(`切片 ${item.index} 的字幕安全带必须完整位于贴片下方`);
      }
      if (sticker.timeline !== undefined || sticker.keyframes !== undefined) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片禁止包含动态轨迹`);
      }
      assertInteger(sticker.subtitleMarginV,
        `切片 ${item.index} teacherSticker.subtitleMarginV`);
      if (Number(item.subtitles?.marginV) !== Number(sticker.subtitleMarginV)) {
        throw new Error(`切片 ${item.index} 的逐视频贴片候选位与字幕安全带不配套`);
      }
      if (item.subtitles?.positionBand !== sticker.subtitleBand) {
        throw new Error(`切片 ${item.index} 的贴片计划与独立字幕固定带不一致`);
      }
    }
    // keywords 可选（缺省 = 无高亮，向后兼容）：非空字符串数组、词条 ≤20 字、去重
    if (item.keywords !== undefined) {
      if (!Array.isArray(item.keywords)) {
        throw new Error(`切片 ${item.index} 的 keywords 必须是数组`);
      }
      const seen = new Set();
      for (const kw of item.keywords) {
        const k = String(kw || "").trim();
        if (!k) throw new Error(`切片 ${item.index} 的 keywords 含空词`);
        if (k.length > 20) throw new Error(`切片 ${item.index} 的 keywords 词条过长（≤20 字）：${k}`);
        if (seen.has(k)) throw new Error(`切片 ${item.index} 的 keywords 重复：${k}`);
        seen.add(k);
      }
    }
  }
  return plan;
}

export function createJobManifest({ jobId, sourcePath, createdAt = new Date().toISOString() }) {
  if (!String(jobId || "").trim()) throw new Error("jobId 不能为空");
  if (!String(sourcePath || "").trim()) throw new Error("sourcePath 不能为空");
  return {
    version: NEWCUT_PIPELINE_VERSION,
    jobId,
    sourcePath,
    stage: JOB_STAGES[0],
    status: JOB_STATUSES[0],
    createdAt,
    updatedAt: createdAt,
    artifacts: {},
    error: null,
  };
}
