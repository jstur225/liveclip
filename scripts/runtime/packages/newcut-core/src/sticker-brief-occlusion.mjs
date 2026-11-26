import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";

function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object") return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
  return JSON.stringify(value);
}

export function validateBriefOcclusion(sticker) {
  const receipt = sticker.briefOcclusionAuthorization;
  const special = sticker.faceClearance === "clear-except-user-approved-brief-occlusion";
  if (!receipt) {
    if (special) throw new Error("短暂遮挡例外缺少本条用户授权");
    return false;
  }
  const scope = receipt.scope;
  const frames = scope?.exceptedFrames;
  if (!special || receipt.approvedBy !== "user" || receipt.decision !== "allow-brief-occlusion"
    || !String(receipt.userReply || "").trim() || !/^[a-zA-Z0-9_-]+$/.test(scope?.batchId || "")
    || scope.index !== sticker.index || scope.recordId !== sticker.recordId
    || scope.evidenceFingerprint !== sticker.evidenceFingerprint || !/^[a-f0-9]{64}$/.test(scope.taskFingerprint || "")
    || !Number.isInteger(scope.totalSampleFrames) || !Array.isArray(frames) || frames.length < 1 || frames.length > 2
    || scope.totalSampleFrames - frames.length < 8 || new Set(frames.map(x => x.frameIndex)).size !== frames.length
    || sticker.faceGapPixelsScope !== "non-excepted-sampled-frames"
    || frames.some(x => !Number.isInteger(x.frameIndex) || x.frameIndex < 1 || x.frameIndex > scope.totalSampleFrames
      || !Number.isInteger(x.sourceTimeMs) || !Number.isInteger(x.outputTimeMs) || !/^[a-f0-9]{64}$/.test(x.sourceFrameSha256 || ""))
    || receipt.requestId !== createHash("sha256").update(canonical(scope)).digest("hex")) {
    throw new Error("短暂遮挡用户授权范围、帧编号或指纹不一致");
  }
  return true;
}

export async function verifyBriefOcclusionFile(sticker, projectRoot) {
  if (!validateBriefOcclusion(sticker)) return;
  const receipt = sticker.briefOcclusionAuthorization;
  const path = resolve(projectRoot, "jobs", receipt.scope.batchId, "teacher-sticker-brief-occlusion-authorizations.json");
  const stored = JSON.parse(await readFile(path, "utf8"));
  if (!stored.items?.some(x => canonical(x) === canonical(receipt))) {
    throw new Error("短暂遮挡用户授权未登记或已变更");
  }
}
