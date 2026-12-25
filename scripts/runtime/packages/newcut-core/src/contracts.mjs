import { STICKER_LAYOUT_POLICY, proportionalStickerPlacement, validateStickerLeftFirst } from "./sticker-layout.mjs";
import { validateBriefOcclusion } from "./sticker-brief-occlusion.mjs";
import { validatePreviewApproval } from "./sticker-preview-approval.mjs";
export const NEWCUT_PIPELINE_VERSION = 1;
export const TEACHER_STICKER_VISUAL_POLICY = STICKER_LAYOUT_POLICY.policyVersion;
export const REVIEW_DRAFT_VISUAL_POLICY = TEACHER_STICKER_VISUAL_POLICY;

export function validateStickerDisableAuthorization(item) {
  const receipt = item.teacherStickerDisableAuthorization;
  const scope = receipt?.scope;
  if (!scope || receipt.decision !== "approve" || receipt.approvedBy !== "user"
    || !String(receipt.userReply || "").trim() || !/^[a-f0-9]{64}$/i.test(String(receipt.requestId || ""))
    || Number(scope.index) !== Number(item.index) || !scope.batchId || !scope.reason
    || !scope.taskFingerprint || !scope.evidenceFingerprint
    || (item.recordId !== undefined && scope.recordId !== item.recordId)
    || (item.teacherStickerDisableEvidenceFingerprint !== undefined
      && scope.evidenceFingerprint !== item.teacherStickerDisableEvidenceFingerprint)) {
    throw new Error(`切片 ${item.index} 关闭贴片须先取得本条用户明确授权`);
  }
  return true;
}

export function validateStickerVisibleFit(sticker) {
  if (!String(sticker.placementZone || "").endsWith("-nearchin")) return false;
  const proof = sticker.visibleFitReview;
  if (!proof || sticker.assetId !== "feiyi" || sticker.canvasWidth !== 1080 || sticker.canvasHeight !== 1920
    || sticker.nativeWidth !== 430 || sticker.nativeHeight !== 252
    || sticker.width !== 430 || sticker.height !== 252 || sticker.scalePercent !== 100
    || sticker.y !== 1120 || sticker.x !== (sticker.placementZone === "left-nearchin" ? 12 : 638)
    || sticker.subtitleBand !== "standard" || sticker.subtitleMarginV !== 480
    || proof.assetSha256 !== sticker.assetSha256 || proof.assetAlphaThreshold !== 16
    || JSON.stringify(proof.nativeVisibleBounds) !== "[12,0,412,234]"
    || proof.subtitleMarginV !== 480 || proof.fontSize !== 85 || proof.maxLines !== 1
    || proof.maxCharsPerLine !== 13 || proof.outlineSafetyPx !== 5
    || !/^[a-f0-9]{64}$/i.test(String(proof.approvedTextFingerprint || ""))) {
    throw new Error("近下巴布局必须绑定原尺寸贴片与原位字幕的真实可见边缘证据");
  }
  for (const name of ["preview", "subtitleInk", "subtitleAss"]) {
    if (!String(proof[`${name}Path`] || "").trim()
      || !/^[a-f0-9]{64}$/i.test(String(proof[`${name}Sha256`] || ""))) {
      throw new Error("近下巴布局缺少ASS/PNG实际预检文件指纹");
    }
  }
  const ink = proof.subtitleInkBounds;
  if (!Array.isArray(ink) || ink.length !== 4 || !ink.every(Number.isInteger)
    || ink[0] < 0 || ink[1] < 0 || ink[2] > 1080 || ink[3] > 1920
    || ink[2] <= ink[0] || ink[3] <= ink[1] || sticker.y + 234 > ink[1] - 5) {
    throw new Error("贴片可见边缘与原位字幕实际字形重叠");
  }
  return true;
}

export const DRAFT_EDITOR_POLICY = "draft-editor-v3";

export function isEditorDraft(clip) {
  const sticker = clip.teacherSticker;
  if (sticker?.visualPolicyVersion !== DRAFT_EDITOR_POLICY) return false;
  if (clip.reviewDraft?.resolution !== "720p" || clip.reviewDraft.humanSubtitlesApproved !== false
    || clip.reviewDraft.stickerRequired !== true || !Array.isArray(clip.draftSubtitles)
    || (clip.approvedSubtitles && clip.approvedSubtitles !== clip.draftSubtitles)
    || !clip.recordId || sticker.recordId !== clip.recordId || sticker.index !== clip.index
    || !String(sticker.reason || "").trim() || sticker.previewApproval || sticker.briefOcclusionAuthorization
    || !STICKER_LAYOUT_POLICY.placementOrder.includes(sticker.placementZone)) {
    throw new Error("自主布局仅适用于对应的720P审核草稿");
  }
  return true;
}

export function validateTeacherStickerVisualPolicy(sticker, clip = null) {
  const editor = clip?.teacherSticker === sticker && isEditorDraft(clip);
  validateBriefOcclusion(sticker);
  if (sticker.scalePercent !== undefined && !STICKER_LAYOUT_POLICY.scalePercents.includes(sticker.scalePercent)) {
    throw new Error("贴片尺寸须选择100%、90%、80%或70%候选");
  }
  if (sticker.visualPolicyVersion !== undefined) {
    if (!STICKER_LAYOUT_POLICY.scalePercents.includes(sticker.scalePercent)
      || (!editor && (![TEACHER_STICKER_VISUAL_POLICY, REVIEW_DRAFT_VISUAL_POLICY].includes(sticker.visualPolicyVersion)
        || !Number.isInteger(sticker.faceGapPixels)
        || sticker.faceGapPixels < Math.ceil(Number(sticker.canvasHeight) * STICKER_LAYOUT_POLICY.minimumFaceGapRatio)))) {
      throw new Error("老师介绍贴片缺少至少3%画高的下巴净空审核或候选尺寸校验");
    }
    const { nativeWidth, nativeHeight, configuredWidthRatio, canvasWidth, canvasHeight } = sticker;
    const approvedRatio = STICKER_LAYOUT_POLICY.widthRatios[sticker.assetId];
    if (![nativeWidth, nativeHeight].every(x => Number.isInteger(x) && x > 0)
      || configuredWidthRatio !== approvedRatio) throw new Error("贴片原尺寸基准缺失或被缩小");
    const expected = proportionalStickerPlacement(sticker, canvasWidth, canvasHeight, sticker.placementZone);
    if (Object.entries(expected).some(([key, value]) => sticker[key] !== value)) {
      throw new Error("贴片尺寸或位置不符合统一比例布局，请重新预检");
    }
    if (!editor) validateStickerLeftFirst(sticker);
  }
  const marginRatio = STICKER_LAYOUT_POLICY.subtitleMarginRatios[sticker.subtitleBand];
  if (marginRatio === undefined) throw new Error("字幕固定带已过期，请重新预检");
  if (sticker.subtitleMarginV !== undefined && marginRatio !== undefined
    && sticker.subtitleMarginV !== Math.round(sticker.canvasHeight * marginRatio)) {
    throw new Error("字幕坐标与审核档位不一致，禁止静默下移");
  }
  if (!editor && sticker.subtitleBand === "lowered") {
    const proof = sticker.subtitleAdjustment;
    if (!proof || proof.originalPositionRejected !== true || String(proof.reason || "").trim().length < 4
      || !String(proof.previewPath || "").trim() || !/^[a-f0-9]{64}$/i.test(String(proof.previewSha256 || ""))
      || sticker.subtitleMarginV !== Math.round(sticker.canvasHeight * marginRatio)) {
      throw new Error("字幕尽量不下移；例外必须提供原位失败原因和静态预览证据");
    }
  }
}

// No record-specific coordinates or old transparent-padding exemptions.
export function matchesApprovedDraftStickerStyle(sticker) {
  try {
    if (![REVIEW_DRAFT_VISUAL_POLICY, DRAFT_EDITOR_POLICY].includes(sticker.visualPolicyVersion)) return false;
    const expected = proportionalStickerPlacement(sticker, sticker.canvasWidth, sticker.canvasHeight, sticker.placementZone);
    return Object.entries(expected).every(([key, value]) => sticker[key] === value);
  } catch { return false; }
}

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
    // Historical Feishu rows can have a signed record number. It is a label,
    // never an offset into the source utterances or the approved captions.
    const signedRecord = Number.isSafeInteger(item.index) && item.index < 0
      && !item.reviewDraft && /^rec[a-zA-Z0-9]+$/.test(item.recordId ?? "")
      && item.strictHumanBoundaries === true && Array.isArray(item.approvedSubtitles)
      && item.approvedSubtitles.length > 0;
    if (!signedRecord) assertInteger(item.index, "index");
    if (item.teacherSticker === null && (item.teacherStickerLayoutFingerprint !== undefined
      || item.reviewDraft?.stickerRequired !== undefined)) {
      validateStickerDisableAuthorization(item);
    }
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
    if (item.wholeSourceRange !== undefined) {
      const range = item.wholeSourceRange;
      const humanPartialRanges = (item.cleanup?.removeSourceRangesMs || [])
        .filter(removal => !String(removal.reason || "").startsWith("FSMN-VAD"));
      const authorization = item.approvalAudit?.wholeSourcePartialEditAuthorization;
      const partialCut = humanPartialRanges.length === 1 && authorization
        && authorization.authorizedBy === "user" && String(authorization.requestId || "").trim()
        && String(authorization.sourceText || "").trim()
        && String(authorization.approvedText || "").trim()
        && humanPartialRanges[0].sourceText === authorization.sourceText
        && Number(humanPartialRanges[0].utteranceIndex) === Number(authorization.utteranceIndex)
        && Number(humanPartialRanges[0].startMs) >= Number(authorization.sourceStartMs)
        && Number(humanPartialRanges[0].endMs) <= Number(authorization.sourceEndMs)
        && item.approvedSubtitles?.some(subtitle => Number(subtitle.utteranceIndex) === Number(authorization.utteranceIndex)
          && String(subtitle.text || "").includes(String(authorization.approvedText)));
      const hasSourceEdits = item.cleanup?.removeSourceRangesMs?.length
        || item.cleanup?.removeUtteranceRanges?.length;
      if (!range || range.startMs !== 0 || !Number.isInteger(range.endMs) || range.endMs <= 0
        || item.hook || item.sourceFile
        || (item.cleanup?.enabled !== false && !(partialCut && item.cleanup?.enabled === true))
        || (hasSourceEdits && !partialCut)) {
        throw new Error(`切片 ${item.index} 的完整口播计划必须保留原片全长和原开头`);
      }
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
      if (!Object.keys(STICKER_LAYOUT_POLICY.subtitleMarginRatios).includes(item.subtitles.positionBand)) {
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
      const editor = isEditorDraft(item);
      if (!editor && !["left", "center", "right"].includes(sticker.subjectPosition)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片缺少有效人物位置判断`);
      }
      if (!editor && !["upper", "middle", "lower", "unknown"].includes(sticker.faceBand)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片缺少有效人物面部纵向区域`);
      }
      if (!editor && sticker.faceClearance !== "clear" && !validateBriefOcclusion(sticker)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片未确认与脸部保留明显空隙`);
      }
      if (!Object.keys(STICKER_LAYOUT_POLICY.subtitleMarginRatios).includes(sticker.subtitleBand)
        || (!editor && sticker.subtitleFaceClearance !== "clear")) {
        throw new Error(`切片 ${item.index} 的字幕没有完成逐视频独立定点`);
      }
      const zones = [...STICKER_LAYOUT_POLICY.placementOrder, "left-nearchin", "right-nearchin"];
      if (!zones.includes(sticker.placementZone)) {
        throw new Error(`切片 ${item.index} 的老师介绍贴片缺少逐视频固定候选位`);
      }
      const [zoneSide, zoneVertical] = sticker.placementZone.split("-");
      const expectedVerticalPlacement = zoneVertical === "nearchin"
        ? "nearchin" : STICKER_LAYOUT_POLICY.verticalPlacement;
      if (sticker.anchor !== `${zoneSide}-middle`
        || sticker.verticalPlacement !== expectedVerticalPlacement) {
        throw new Error(`切片 ${item.index} 的逐视频固定候选位与实际贴片位置不一致`);
      }
      if (!editor) validateStickerLeftFirst(sticker);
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
      const previewFit = validatePreviewApproval(sticker, item);
      const visibleFit = validateStickerVisibleFit(sticker);
      if (visibleFit && (item.reviewDraft || item.subtitles?.fontSize !== 85
        || item.subtitles?.maxLines !== 1 || item.subtitles?.maxCharsPerLine !== 13)) {
        throw new Error("近下巴布局必须保留正式成片的原字幕样式");
      }
      if (item.reviewDraft || sticker.visualPolicyVersion !== undefined) {
        validateTeacherStickerVisualPolicy(sticker, item);
      }
      if (item.reviewDraft && (sticker.subtitleBand !== "standard"
        || Number(sticker.subtitleMarginV) !== Math.round(Number(sticker.canvasHeight) * 0.25))
        && sticker.subtitleBand !== "lowered") {
        throw new Error(`切片 ${item.index} 的审核草稿字幕优先保持原位置，下移须有静态预览证据`);
      }
      if (item.reviewDraft?.stickerRequired && !matchesApprovedDraftStickerStyle(sticker)) {
        throw new Error(`切片 ${item.index} 的贴片不符合当前素材布局，请重新预检`);
      }
      if (!visibleFit && !previewFit && Math.max(Number(sticker.y), subtitleTop)
        < Math.min(Number(sticker.y) + Number(sticker.height), subtitleBottom)) {
        throw new Error(`切片 ${item.index} 的贴片与字幕纵向安全带相交`);
      }
      if (!visibleFit && !previewFit
        && subtitleTop < Number(sticker.y) + Number(sticker.height)) {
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
