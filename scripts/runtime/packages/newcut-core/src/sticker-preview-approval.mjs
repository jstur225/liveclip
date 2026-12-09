import { createHash } from "node:crypto";
import { readFileSync, statSync } from "node:fs";
import { isAbsolute, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const PROJECT_ROOT = fileURLToPath(new URL("../../../../../", import.meta.url));
const KIND = "user-confirmed-draft-sticker-preview-v1";
const HASH = /^[a-f0-9]{64}$/i;

function requireValue(condition, message) {
  if (!condition) throw new Error(`已确认贴片预览：${message}`);
}

function same(a, b) {
  if (a === b) return true;
  if (Array.isArray(a) || Array.isArray(b)) {
    return Array.isArray(a) && Array.isArray(b) && a.length === b.length
      && a.every((value, index) => same(value, b[index]));
  }
  if (a && b && typeof a === "object" && typeof b === "object") {
    const keys = Object.keys(a);
    return keys.length === Object.keys(b).length && keys.every(key => same(a[key], b[key]));
  }
  return false;
}

function checkedFile(path, digest) {
  requireValue(typeof path === "string" && isAbsolute(path) && HASH.test(String(digest || "")),
    "实际证据路径或SHA无效");
  const bytes = readFileSync(path);
  requireValue(createHash("sha256").update(bytes).digest("hex").toLowerCase() === digest.toLowerCase(),
    "实际证据文件已变化");
  return bytes;
}

function uniqueItems(items, name, count = null) {
  requireValue(Array.isArray(items) && (count === null || items.length === count), `${name}数量无效`);
  requireValue(items.every(item => item && Number.isInteger(item.index) && item.index > 0
    && typeof item.recordId === "string" && item.recordId.trim()), `${name}身份无效`);
  requireValue(new Set(items.map(item => item.index)).size === items.length
    && new Set(items.map(item => item.recordId)).size === items.length, `${name}存在重复记录`);
}

// Compare every original plan field; renderer-derived fields may be additional.
function comparePlan(expected, actual, path = "") {
  if (["teacherSticker", "reviewDraft.stickerRequired", "subtitles.marginV", "subtitles.positionBand"].includes(path)) return;
  if (Array.isArray(expected)) {
    requireValue(Array.isArray(actual) && expected.length === actual.length, `原计划数组已变化：${path}`);
    expected.forEach((value, index) => comparePlan(value, actual[index], `${path}[${index}]`));
  } else if (expected && typeof expected === "object") {
    requireValue(actual && typeof actual === "object" && !Array.isArray(actual), `原计划已变化：${path}`);
    for (const [key, value] of Object.entries(expected)) {
      comparePlan(value, actual[key], path ? `${path}.${key}` : key);
    }
  } else {
    requireValue(expected === actual, `原计划字段已变化：${path}`);
  }
}

function verifyStableSource(document, actualSourcePath = null) {
  const identity = document.sourceIdentityAtPreview;
  requireValue(identity && HASH.test(String(identity.semanticSha256 || ""))
    && typeof identity.video === "string" && isAbsolute(identity.video)
    && Number.isSafeInteger(identity.videoSize) && identity.videoSize > 0
    && Number.isFinite(identity.videoMtimeNs), "源素材稳定身份缺失");
  checkedFile(document.semanticSourcePath, identity.semanticSha256);
  if (actualSourcePath !== null) {
    requireValue(resolve(actualSourcePath).toLowerCase() === resolve(identity.video).toLowerCase(),
      "实际编码源文件不是已确认预览源文件");
  }
  const stat = statSync(identity.video, { bigint: true });
  requireValue(Number(stat.size) === identity.videoSize && Number(stat.mtimeNs) === Number(identity.videoMtimeNs),
    "源视频大小或修改时间已变化");
}

function readApproval(sticker) {
  const receipt = sticker?.previewApproval;
  if (receipt === undefined || receipt === null) return null;
  requireValue(receipt && typeof receipt === "object" && !Array.isArray(receipt), "缺少本条授权绑定");
  const document = JSON.parse(checkedFile(receipt.approvalPath, receipt.approvalSha256).toString("utf8"));
  requireValue(document.kind === KIND && document.status === "actual-user-approval-received"
    && typeof document.userReply === "string" && document.userReply.trim()
    && typeof document.batchId === "string" && /^[A-Za-z0-9_-]+$/.test(document.batchId)
    && receipt.batchId === document.batchId, "缺少实际用户批准或类型/批次不符");
  uniqueItems(document.items, "授权记录");
  requireValue(document.items.length > 0, "授权记录不能为空");
  uniqueItems(document.plans, "绑定原计划");
  requireValue(document.plans.length >= document.items.length
    && Array.isArray(document.recordIds) && document.recordIds.length === document.items.length
    && new Set(document.recordIds).size === document.recordIds.length
    && document.items.every(item => document.recordIds.includes(item.recordId)), "授权集合与记录集合不符");
  const manifest = JSON.parse(checkedFile(document.previewManifestPath, document.previewManifestSha256).toString("utf8"));
  requireValue(manifest.complete === true && manifest.previewOnly === true
    && manifest.batchId === document.batchId, "原预览未完成或不属于本批次");
  uniqueItems(manifest.items, "原预览记录", document.items.length);
  requireValue(manifest.items.every(item => document.items.some(approved => approved.index === item.index
    && approved.recordId === item.recordId)), "原预览与批准集合不符");
  checkedFile(document.titleLayoutPath, document.titleLayoutSha256);
  verifyStableSource(document);

  for (const approved of document.items) {
    const preview = manifest.items.find(item => item.index === approved.index && item.recordId === approved.recordId);
    const original = document.plans.find(item => item.index === approved.index && item.recordId === approved.recordId);
    requireValue(original && original.reviewDraft && original.reviewDraft.humanSubtitlesApproved === false
      && original.reviewDraft.resolution === "720p", "缺少本条原始草稿计划");
    const geometry = approved.geometry;
    const base = preview.originalGeometry;
    requireValue(approved.canvasWidth === 720 && approved.canvasHeight === 1280
      && approved.scalePercent === 80 && approved.placementZone === "right-middle"
      && geometry && same(geometry, preview.previewGeometry)
      && ["x", "y", "width", "height", "scalePercent"].every(key => Number.isInteger(geometry[key]))
      && geometry.scalePercent === 80 && geometry.width > 0 && geometry.height > 0
      && geometry.x === 720 - geometry.width && geometry.y >= 0
      && geometry.y + geometry.height <= 1280
      && base && Number.isInteger(base.width) && Number.isInteger(base.height)
      && geometry.width === Math.round(base.width * 0.8) && geometry.height === Math.round(base.height * 0.8)
      && geometry.y > base.y, "只能使用本条已确认的右侧80%下移几何");
    requireValue(Number.isInteger(approved.minimumCaptionRectangleGapPixels)
      && approved.minimumCaptionRectangleGapPixels >= 5
      && approved.minimumCaptionRectangleGapPixels === preview.minimumCaptionRectangleGapPixels
      && preview.minimumCaptionGlyphTop - geometry.y - geometry.height === approved.minimumCaptionRectangleGapPixels,
    "贴片底边未与真实字幕保留已确认间隙");
    requireValue(approved.assetSha256 === preview.assetSha256
      && resolve(approved.assetPath) === resolve(preview.assetPath)
      && approved.subtitleAssSha256 === preview.assSha256
      && resolve(approved.subtitleAssPath) === resolve(preview.assPath)
      && approved.sourceEvidenceFingerprint === preview.sourceEvidenceFingerprint
      && HASH.test(String(approved.sourceEvidenceFingerprint || "")), "贴片、ASS或源证据绑定不符");
    checkedFile(approved.assetPath, approved.assetSha256);
    checkedFile(approved.subtitleAssPath, approved.subtitleAssSha256);
    requireValue(approved.contactSheetPath === preview.contactSheet
      && approved.contactSheetSha256 === preview.contactSheetSha256
      && approved.previewComparisonPath === preview.representativeComparison
      && approved.previewComparisonSha256 === preview.representativeComparisonSha256, "已展示预览绑定不符");
    checkedFile(approved.contactSheetPath, approved.contactSheetSha256);
    checkedFile(approved.previewComparisonPath, approved.previewComparisonSha256);
    requireValue(Array.isArray(preview.frames) && preview.frames.length === 10
      && new Set(preview.frames.map(frame => frame.frameIndex)).size === 10, "必须保留十张真实预览帧");
    for (const frame of preview.frames) {
      requireValue(Number.isInteger(frame.frameIndex) && frame.frameIndex >= 1 && frame.frameIndex <= 10
        && Number.isInteger(frame.outputTimeMs) && frame.outputTimeMs >= 0
        && Number.isInteger(frame.sourceTimeMs) && frame.sourceTimeMs >= 0
        && HASH.test(String(frame.nativeSourceReferenceSha256 || ""))
        && frame.captionStickerIntersectionPixels === 0, "预览帧身份、时刻或字幕碰撞不符");
      checkedFile(frame.source720Path, frame.source720Sha256);
      checkedFile(frame.assAlphaPath, frame.assAlphaSha256);
      checkedFile(frame.right100?.path, frame.right100?.sha256);
      checkedFile(frame.right80lower?.path, frame.right80lower?.sha256);
      if (frame.captionGlyphBounds !== null) {
        const bounds = frame.captionGlyphBounds;
        requireValue(Array.isArray(bounds) && bounds.length === 4 && bounds.every(Number.isInteger)
          && bounds[0] >= 0 && bounds[1] >= 640 && bounds[2] <= 720 && bounds[3] <= 1280
          && bounds[2] > bounds[0] && bounds[3] > bounds[1]
          && bounds[1] - geometry.y - geometry.height >= approved.minimumCaptionRectangleGapPixels
          && frame.captionRectangleGapPixels === bounds[1] - geometry.y - geometry.height,
        "实际字幕字形与贴片间隙不符");
      }
    }
  }
  const selected = document.items.find(item => item.index === receipt.index && item.recordId === receipt.recordId);
  requireValue(selected && sticker.index === receipt.index && sticker.recordId === receipt.recordId,
    "授权不能转用其他记录");
  requireValue(sticker.canvasWidth === 720 && sticker.canvasHeight === 1280
    && sticker.scalePercent === 80 && sticker.placementZone === "right-middle"
    && sticker.anchor === "right-middle" && sticker.verticalPlacement === "lower"
    && sticker.subtitleBand === "standard" && sticker.subtitleMarginV === 320
    && ["x", "y", "width", "height"].every(key => sticker[key] === selected.geometry[key])
    && sticker.assetSha256 === selected.assetSha256
    && resolve(PROJECT_ROOT, sticker.assetPath) === resolve(selected.assetPath), "实际贴片或字幕不等于本条确认预览");
  return { document, selected };
}

export function validatePreviewApproval(sticker, clip = null) {
  const approval = readApproval(sticker);
  if (!approval) return null;
  if (clip !== null) {
    requireValue(clip?.reviewDraft && clip.reviewDraft.humanSubtitlesApproved === false
      && clip.reviewDraft.resolution === "720p"
      && clip.index === approval.selected.index && clip.recordId === approval.selected.recordId
      && clip.subtitles?.marginV === 320 && clip.subtitles?.positionBand === "standard",
    "预览授权只适用于本条720P草稿及原位字幕");
    const original = approval.document.plans.find(item => item.index === clip.index && item.recordId === clip.recordId);
    comparePlan(original, clip);
  }
  return approval.selected;
}

export function verifyPreviewSource(sticker, actualSourcePath) {
  const approval = readApproval(sticker);
  if (approval) verifyStableSource(approval.document, actualSourcePath);
}

export function verifyPreviewAss(sticker, assPath) {
  const approval = readApproval(sticker);
  if (approval) checkedFile(assPath, approval.selected.subtitleAssSha256);
}
