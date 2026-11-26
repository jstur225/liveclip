import { readFileSync } from "node:fs";

// Both the Python planner and the encoder read this one layout policy.
export const STICKER_LAYOUT_POLICY = JSON.parse(readFileSync(
  new URL("../../../../../config/teacher-sticker-layout.json", import.meta.url), "utf8",
));

export function proportionalStickerPlacement(asset, canvasWidth, canvasHeight, zone) {
  const policy = STICKER_LAYOUT_POLICY;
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
  const width = Math.round(originalWidth * ratio), height = Math.round(originalHeight * ratio);
  const margin = policy.edgeSafeAssetSha256.includes(asset.assetSha256)
    ? 0 : Math.round(referenceWidth * policy.defaultHorizontalMarginRatio * ratio);
  let x = side === "left" ? margin : canvasWidth - margin - width;
  let y = Math.round(Math.min(Math.max(safeTop,
    Math.round(referenceHeight * policy.middleTopRatio)), safeBottom - originalHeight,
    referenceHeight - Math.round(referenceHeight * policy.subtitleMarginRatios.standard)
      - policy.subtitleSafetyLineHeight - originalHeight) * ratio);
  if (vertical === "nearchin") {
    if (asset.assetId !== "feiyi" || canvasWidth !== 1080 || canvasHeight !== 1920) {
      throw new Error("此近下巴候选仅适用于菲一老师1080P原尺寸贴片");
    }
    x = side === "left" ? 12 : canvasWidth - 12 - width;
    y = 1120;
  }
  return { x, y, width, height, anchor: `${side}-middle`, verticalPlacement: vertical };
}

export function validateStickerLeftFirst(sticker) {
  if (!String(sticker.placementZone).startsWith("right-")) return;
  const proof = sticker.leftPlacementRejected;
  if (!proof || !["blocked", "insufficient-gap", "uncertain"].includes(proof.faceClearance)
    || String(proof.reason || "").trim().length < 4) {
    throw new Error("默认靠左；换右侧须填写leftPlacementRejected的遮脸或净空不足证据和原因");
  }
}
