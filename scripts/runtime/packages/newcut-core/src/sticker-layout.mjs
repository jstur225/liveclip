import { readFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { validatePreviewApproval } from "./sticker-preview-approval.mjs";

// Both the Python planner and the encoder read this one layout policy.
export const STICKER_LAYOUT_POLICY = JSON.parse(readFileSync(
  new URL("../../../../../config/teacher-sticker-layout.json", import.meta.url), "utf8",
));

export function proportionalStickerPlacement(asset, canvasWidth, canvasHeight, zone, scalePercent = asset.scalePercent ?? 100) {
  const policy = STICKER_LAYOUT_POLICY;
  const approved = validatePreviewApproval(asset);
  if (approved) {
    if (canvasWidth !== 720 || canvasHeight !== 1280 || zone !== "right-middle" || scalePercent !== 80) throw new Error("已确认贴片预览画布或尺寸已变");
    const {x,y,width,height} = approved.geometry;
    return {x,y,width,height,anchor:"right-middle",verticalPlacement:policy.verticalPlacement};
  }
  if (!Number.isInteger(scalePercent) || !policy.scalePercents.includes(scalePercent)) {
    throw new Error("贴片尺寸须选择100%、90%、80%或70%候选");
  }
  const [side, vertical] = String(zone).split("-");
  if (![...policy.placementOrder, "left-nearchin", "right-nearchin"].includes(zone)) {
    throw new Error("贴片候选已过期，请重新预检");
  }
  const ratio = Math.min(canvasWidth, canvasHeight) / policy.referenceShortEdge;
  const referenceWidth = canvasWidth / ratio, referenceHeight = canvasHeight / ratio;
  const safeTop = Math.round(referenceHeight * policy.safeTopRatio);
  const safeBottom = Math.round(referenceHeight * policy.safeBottomRatio);
  const originalWidth = Math.min(asset.nativeWidth,
    Math.round(policy.referenceShortEdge * asset.configuredWidthRatio),
    Math.max(1, Math.floor((safeBottom - safeTop) * asset.nativeWidth / asset.nativeHeight)));
  const originalHeight = Math.round(originalWidth * asset.nativeHeight / asset.nativeWidth);
  const scale = scalePercent / 100;
  const width = Math.round(originalWidth * scale * ratio), height = Math.round(originalHeight * scale * ratio);
  const margin = policy.edgeSafeAssetSha256.includes(asset.assetSha256)
    ? 0 : Math.round(referenceWidth * policy.defaultHorizontalMarginRatio * ratio);
  let x = side === "left" ? margin : canvasWidth - margin - width;
  const subtitleBand = asset.subtitleBand ?? "standard";
  const subtitleRatio = policy.subtitleMarginRatios[subtitleBand];
  if (subtitleRatio === undefined) throw new Error("字幕固定带已过期，请重新预检");
  const subtitleTop = referenceHeight - Math.round(referenceHeight * subtitleRatio)
    - policy.subtitleSafetyLineHeight;
  const referenceY = Math.max(safeTop, Math.min(safeBottom - originalHeight,
    subtitleTop - originalHeight));
  // Anchor the bottom at the lowest approved safe edge; shrinking moves the top down.
  let y = Math.round((referenceY + originalHeight) * ratio) - height;
  const approvedShiftDownPx = asset.approvedShiftDownPx ?? 0;
  if (approvedShiftDownPx !== 0) {
    const proof = asset.subtitleAdjustment;
    if (approvedShiftDownPx !== 58 || subtitleBand !== "lowered"
      || canvasWidth !== 1080 || canvasHeight !== 1920
      || proof?.originalPositionRejected !== true
      || !String(proof.reason || "").trim()
      || !String(proof.previewPath || "").trim()
      || !/^[a-f0-9]{64}$/i.test(String(proof.previewSha256 || ""))) {
      throw new Error("贴片下移超出本批用户确认预览批准范围");
    }
    let previewHash;
    try { previewHash = createHash("sha256").update(readFileSync(proof.previewPath)).digest("hex"); }
    catch { throw new Error("贴片下移批准预览缺失或无法读取"); }
    if (previewHash !== String(proof.previewSha256).toLowerCase()) {
      throw new Error("贴片下移批准预览SHA不匹配");
    }
    y += Math.round(approvedShiftDownPx * ratio);
    if (y + height > Math.round((subtitleTop - 5) * ratio)) {
      throw new Error("贴片下移后未能在字幕上方保留5px安全间距");
    }
  }
  if (vertical === "nearchin") {
    if (scalePercent !== 100 || asset.assetId !== "feiyi" || canvasWidth !== 1080 || canvasHeight !== 1920) {
      throw new Error("此近下巴候选仅适用于菲一老师1080P原尺寸贴片");
    }
    x = side === "left" ? 12 : canvasWidth - 12 - width;
    y = 1120;
  }
  return { x, y, width, height, anchor: `${side}-middle`,
    verticalPlacement: vertical === "nearchin" ? vertical : policy.verticalPlacement };
}

export function validateStickerLeftFirst(sticker) {
  if (!String(sticker.placementZone).startsWith("right-")) return;
  const proof = sticker.leftPlacementRejected;
  if (!proof || !["blocked", "insufficient-gap", "uncertain"].includes(proof.faceClearance)
    || String(proof.reason || "").trim().length < 4) {
    throw new Error("默认靠左；换右侧须填写leftPlacementRejected的遮脸或净空不足证据和原因");
  }
}
