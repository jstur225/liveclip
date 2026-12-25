#!/usr/bin/env node
import { validatePreviewApproval, verifyPreviewAss, verifyPreviewSource } from "../packages/newcut-core/src/sticker-preview-approval.mjs";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { basename, dirname, extname, isAbsolute, join, relative, resolve } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { analyzeCompact, compactFilters, compactTimeline } from "./dbs-compact.mjs";
import { verifyBriefOcclusionFile } from "../packages/newcut-core/src/sticker-brief-occlusion.mjs";
import { isEditorDraft } from "../packages/newcut-core/src/contracts.mjs";
import {
  allTimedWords,
  applyBoundaryPadding,
  buildCleanupPlan,
  buildEditTimeline,
  captionsToAss,
  closeManualRemovalSeams,
  groupCaptions,
  mapApprovedSubtitlesToOutput,
  mapWordsToOutput,
  matchesApprovedDraftStickerStyle,
  TEACHER_STICKER_VISUAL_POLICY,
  STICKER_LAYOUT_POLICY,
  validateStickerLeftFirst,
  validateTeacherStickerVisualPolicy,
  validateStickerVisibleFit,
  readSourceUtterances,
  resolveUtteranceRange,
  spokenUtterances,
  subtractRemovalRanges,
  validateApprovedSubtitleCompleteness,
  validateEditTimeline,
  validateSemanticPlan,
  titleDisabled,
} from "../packages/newcut-core/src/index.mjs";

const execFileAsync = promisify(execFile);
const MAX_BUFFER = 100 * 1024 * 1024;
const PROJECT_ROOT = resolve(fileURLToPath(new URL("../../../", import.meta.url)));
const BUNDLED_FONT_DIR = resolve(
  process.env.NEWCUT_FONT_DIR || join(PROJECT_ROOT, "assets", "fonts"),
);
const TEACHER_STICKER_DIR = resolve(PROJECT_ROOT, "assets", "teacher-stickers");
const TEACHER_MATERIAL_DIR = resolve(PROJECT_ROOT, "素材");

function parseArgs(argv) {
  const options = {};
  for (let index = 0; index < argv.length; index += 2) {
    options[argv[index]?.replace(/^--/, "")] = argv[index + 1];
  }
  for (const required of ["video", "transcript", "plan"]) {
    if (!options[required]) throw new Error(`缺少 --${required}`);
  }
  return options;
}

function safeName(value) {
  return String(value || "clip")
    .replace(/[\\/:*?"<>|]/g, "_")
    .replace(/\s+/g, " ")
    .trim()
    // libass 在 Windows 下用旧式 fopen 打开字幕文件，无法处理非 ASCII 路径，
    // 因此字幕文件名也必须限定为 ASCII，否则渲染报 "Could not create a libass track"。
    .replace(/[^\x20-\x7E]/g, "_")
    .slice(0, 60);
}

// 视频文件名：序号 + 高光点（保留中文，仅去掉 Windows 文件系统非法字符）。
// 注意：ffmpeg 写文件用自身 I/O，支持中文名；只有 libass 读的 .ass 才必须 ASCII。
function displayName(value) {
  return String(value || "clip")
    .replace(/[\\/:*?"<>|]/g, "_")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/^[. ]+|[. ]+$/g, "")
    .slice(0, 50);
}

function parseRate(value) {
  const [numerator, denominator] = String(value || "24/1").split("/").map(Number);
  const rate = denominator ? numerator / denominator : numerator;
  return Number.isFinite(rate) && rate > 0 ? rate : Number.NaN;
}

export function selectVideoFrameRate(stream) {
  const average = parseRate(stream?.avg_frame_rate);
  const nominal = parseRate(stream?.r_frame_rate);
  const isSane = value => Number.isFinite(value) && value >= 1 && value <= 240;
  const averageSane = isSane(average);
  const nominalSane = isSane(nominal);

  if (averageSane && nominalSane) {
    const ratio = average / nominal;
    if (ratio >= 0.5 && ratio <= 2) {
      return { fps: average, source: "avg_frame_rate", average, nominal };
    }
    return {
      fps: nominal,
      source: "r_frame_rate_fallback",
      average,
      nominal,
      reason: "avg_frame_rate 与名义帧率相差超过 2 倍",
    };
  }
  if (averageSane) {
    return { fps: average, source: "avg_frame_rate", average, nominal };
  }
  if (nominalSane) {
    return {
      fps: nominal,
      source: "r_frame_rate_fallback",
      average,
      nominal,
      reason: "avg_frame_rate 超出 1-240fps 安全范围",
    };
  }
  return {
    fps: 24,
    source: "default_fallback",
    average,
    nominal,
    reason: "ffprobe 未提供可信帧率",
  };
}

export function deliveryCanvasForVideo(video) {
  if (!Number.isFinite(Number(video?.width))
    || !Number.isFinite(Number(video?.height))
    || Number(video.width) <= 0 || Number(video.height) <= 0) {
    throw new Error("无法根据无效视频尺寸确定交付画布");
  }
  const shortSide = Number(video.reviewDraftShortSide || 1080);
  if (![720, 1080].includes(shortSide)) throw new Error("交付短边仅支持720/1080");
  const longSide = shortSide * 16 / 9;
  return Number(video.height) > Number(video.width)
    ? { width: shortSide, height: longSide }
    : { width: longSide, height: shortSide };
}

export function validateReviewDraftPlan(plan, mode) {
  if (mode !== undefined && mode !== "720p") throw new Error("审核草稿仅支持720p");
  for (const clip of plan) {
    if (mode === "720p") {
      if (clip.reviewDraft?.humanSubtitlesApproved !== false
          || !Array.isArray(clip.draftSubtitles) || !clip.draftSubtitles.length
          || clip.approvedSubtitles) {
        throw new Error("草稿必须明确未人工审字幕，使用独立draftSubtitles");
      }
      if (clip.reviewDraft.stickerRequired && !clip.teacherSticker) throw new Error("审核草稿缺少介绍贴片");
      // Reuse timing validation without writing a human-approved artifact.
      validateSemanticPlan([{ ...clip, approvedSubtitles: clip.draftSubtitles }]);
    } else if (clip.reviewDraft || clip.draftSubtitles) {
      throw new Error("AI字幕草稿必须通过显式--review-draft 720p入口");
    }
  }
}

/** 历史批次兼容：解析旧 editedContent。正式计划使用 approvedSubtitles。 */
function parseEditedContent(content) {
  if (!content || typeof content !== "string") return null;
  const lines = content.split("\n").filter(line => line.trim());
  if (!lines.length) return null;

  const captions = [];
  const timeRegex = /^\[(\d{2}):(\d{2}):(\d{2})\]\s*(.*)/;
  const timeRegexShort = /^\[(\d{2}):(\d{2})\]\s*(.*)/;

  for (const line of lines) {
    let match = line.match(timeRegex);
    if (match) {
      const [, hh, mm, ss, text] = match;
      const startMs = (Number(hh) * 3600 + Number(mm) * 60 + Number(ss)) * 1000;
      captions.push({ startMs, endMs: startMs + 3000, text: text.trim() });
      continue;
    }
    match = line.match(timeRegexShort);
    if (match) {
      const [, mm, ss, text] = match;
      const startMs = (Number(mm) * 60 + Number(ss)) * 1000;
      captions.push({ startMs, endMs: startMs + 3000, text: text.trim() });
      continue;
    }
    // 如果没有时间戳格式，跳过
  }

  // 修正 endMs：用下一条的 startMs 作为上一条的 endMs
  for (let i = 0; i < captions.length - 1; i++) {
    captions[i].endMs = captions[i + 1].startMs;
  }
  // 最后一条的 endMs 保持 3 秒（会在后续被 clip 边界修正）

  return captions.length > 0 ? captions : null;
}

async function probeVideo(videoPath) {
  const { stdout } = await execFileAsync(process.env.FFPROBE_BIN || "ffprobe", [
    "-v", "error",
    "-show_streams",
    "-show_format",
    "-of", "json",
    videoPath,
  ], { maxBuffer: MAX_BUFFER });
  const data = JSON.parse(stdout);
  const video = data.streams.find(stream => stream.codec_type === "video");
  const audio = data.streams.find(stream => stream.codec_type === "audio");
  if (!video || !audio) throw new Error("源文件必须同时包含视频流和音频流");
  const sideRotation = (video.side_data_list || [])
    .find(item => Number.isFinite(Number(item.rotation)))?.rotation;
  const rotation = Number(sideRotation ?? video.tags?.rotate ?? 0);
  const normalizedRotation = ((Math.round(rotation) % 360) + 360) % 360;
  const swapsAxes = normalizedRotation === 90 || normalizedRotation === 270;
  const storageWidth = Number(video.width);
  const storageHeight = Number(video.height);
  const frameRate = selectVideoFrameRate(video);
  return {
    duration: Number(data.format?.duration),
    width: swapsAxes ? storageHeight : storageWidth,
    height: swapsAxes ? storageWidth : storageHeight,
    storageWidth,
    storageHeight,
    rotation,
    fps: frameRate.fps,
    frameRateAudit: frameRate,
    sampleRate: Number(audio.sample_rate || 44100),
    channelLayout: audio.channel_layout || "stereo",
  };
}

function resolveSemanticSelections(plan, utterances) {
  return plan.map((item, index) => {
    const range = resolveUtteranceRange(
      utterances,
      item.startUtteranceIndex,
      item.endUtteranceIndex,
      `计划第 ${index + 1} 段`,
    );
    return {
      ...item,
      index: item.index || index + 1,
      start: range.startMs / 1000,
      end: range.endMs / 1000,
      text: range.text,
    };
  });
}

function keptDurationMs(range, removals) {
  if (range.endMs <= range.startMs) return 0;
  return subtractRemovalRanges(range, removals)
    .reduce((sum, span) => sum + span.sourceEndMs - span.sourceStartMs, 0);
}

function resolveHook(item, utterances, bodyRange, removals) {
  if (!item.hook) {
    return { range: null, audit: { status: "none", reason: "选题未提供高光片段" } };
  }
  const semanticRange = resolveUtteranceRange(
    utterances,
    item.hook.startUtteranceIndex,
    item.hook.endUtteranceIndex,
    `切片 ${item.index} 的钩子`,
  );
  const hasExactRange = Number.isFinite(Number(item.hook.sourceStartMs))
    && Number.isFinite(Number(item.hook.sourceEndMs));
  const range = hasExactRange ? {
    ...semanticRange,
    startMs: Number(item.hook.sourceStartMs),
    endMs: Number(item.hook.sourceEndMs),
  } : semanticRange;
  const maxHookDurationMs = 5000;
  const semanticDurationMs = range.endMs - range.startMs;
  if (semanticDurationMs > maxHookDurationMs) {
    throw new Error(
      `切片 ${item.index} 的高光实际时长 ${(semanticDurationMs / 1000).toFixed(2)} 秒，不能超过5秒`,
    );
  }
  // 高光媒体边界必须严格等于所选语义句段。旧版前后补边会把相邻句的
  // 末字/语气词带进高光，形成“单”“啊”这类孤立片头片尾。
  // 切点自然度由音视频淡入淡出处理，绝不再通过跨句取词实现。
  const startMs = range.startMs;
  const endMs = range.endMs;
  if (startMs < bodyRange.startMs || endMs > bodyRange.endMs) {
    throw new Error(`切片 ${item.index} 的高光精确时间不在正文范围内`);
  }
  if (startMs >= endMs) throw new Error(`切片 ${item.index} 的钩子不在正文范围内`);
  const cleanedBodyOffsetMs = keptDurationMs(
    { startMs: bodyRange.startMs, endMs: range.startMs }, removals,
  );
  const keptHookDurationMs = keptDurationMs({ startMs, endMs }, removals);
  if (keptHookDurationMs <= 0) {
    return {
      range: null,
      audit: { status: "suppressed", reason: "高光内容已被人工终稿删除" },
    };
  }
  if (keptHookDurationMs > maxHookDurationMs) {
    throw new Error(`切片 ${item.index} 的清理后高光不能超过5秒`);
  }
  return {
    range: {
      startMs,
      endMs,
      semanticStartMs: semanticRange.startMs,
      semanticEndMs: semanticRange.endMs,
      text: range.text,
      reason: item.hook.reason || "",
      appeal: item.hook.appeal || [],
      cleanedBodyOffsetMs,
    },
    audit: {
      status: "selected",
      cleanedBodyOffsetMs,
      keptHookDurationMs,
      boundaryPolicy: "exact-selected-utterances-no-cross-padding",
    },
  };
}

export function selectConcatSegment(segments, startMs, endMs) {
  return segments.find(segment => (
    startMs >= segment.timelineStartMs && endMs <= segment.timelineEndMs
  )) || null;
}

async function resolveConcatSegments(videoPath, video) {
  if (video.frameRateAudit.source === "avg_frame_rate") return [];
  const sourceDir = dirname(videoPath);
  const listPath = join(sourceDir, "concat.txt");
  let text;
  try {
    text = await readFile(listPath, "utf-8");
  } catch (error) {
    if (error?.code === "ENOENT") return [];
    throw error;
  }
  const entries = text.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  if (!entries.length) throw new Error(`concat 清单为空：${listPath}`);
  const segments = [];
  let timelineStartMs = 0;
  for (const [index, line] of entries.entries()) {
    const match = line.match(/^file\s+'(.+)'$/);
    if (!match) throw new Error(`concat 清单第 ${index + 1} 行格式无效：${line}`);
    const segmentPath = resolve(sourceDir, match[1]);
    const segmentRelative = relative(sourceDir, segmentPath);
    if (!segmentRelative || segmentRelative.startsWith("..") || isAbsolute(segmentRelative)) {
      throw new Error(`concat 分段越出母片目录：${match[1]}`);
    }
    const segmentVideo = await probeVideo(segmentPath);
    if (!Number.isFinite(segmentVideo.duration) || segmentVideo.duration <= 0) {
      throw new Error(`concat 分段时长无效：${segmentPath}`);
    }
    const durationMs = Math.round(segmentVideo.duration * 1000);
    segments.push({
      index: index + 1,
      path: segmentPath,
      file: basename(segmentPath),
      timelineStartMs,
      timelineEndMs: timelineStartMs + durationMs,
      durationMs,
      video: segmentVideo,
    });
    timelineStartMs += durationMs;
  }
  console.warn(
    `[媒体探测] 母片时间轴异常，启用 concat 原分段映射：${segments.length} 段，`
    + `总时长 ${(timelineStartMs / 1000).toFixed(3)} 秒`,
  );
  return segments;
}

function resolveClipMedia(clip, videoPath, video, concatSegments) {
  if (clip.sourceFile) {
    return {
      path: resolve(clip.sourceFile),
      video: null,
      inputSeekSeconds: Number(clip.start),
      audit: { source: "explicit", file: String(clip.sourceFile) },
    };
  }
  if (!concatSegments.length) {
    return {
      path: videoPath,
      video,
      inputSeekSeconds: Number(clip.start),
      audit: { source: "master", file: basename(videoPath) },
    };
  }
  const segment = selectConcatSegment(
    concatSegments, Number(clip.startMs), Number(clip.endMs));
  if (!segment) {
    throw new Error(
      `切片 ${clip.index} 跨越 concat 分段边界，异常母片不能安全直接渲染`,
    );
  }
  return {
    path: segment.path,
    video: segment.video,
    inputSeekSeconds: Math.max(
      0, (Number(clip.startMs) - segment.timelineStartMs) / 1000),
    audit: {
      source: "concat-segment",
      file: segment.file,
      segmentIndex: segment.index,
      timelineStartMs: segment.timelineStartMs,
      timelineEndMs: segment.timelineEndMs,
      localClipStartMs: Number(clip.startMs) - segment.timelineStartMs,
      localClipEndMs: Number(clip.endMs) - segment.timelineStartMs,
    },
  };
}

function resolveCleanupConfig(item, utterances, words) {
  const cleanup = item.cleanup || {};
  const semanticRemovals = (cleanup.removeUtteranceRanges || []).map((range, index) => {
    const resolved = resolveUtteranceRange(
      utterances,
      range.startUtteranceIndex,
      range.endUtteranceIndex,
      `切片 ${item.index} 的人工整句删除项 ${index + 1}`,
    );
    return {
      startMs: resolved.startMs,
      endMs: resolved.endMs,
      reason: range.reason || "飞书人工终稿删除整句",
    };
  });
  const wordRemovals = (cleanup.removeWordRanges || []).map((range, index) => {
    const startUtterance = utterances[Number(range.startUtteranceIndex)];
    const endUtterance = utterances[Number(range.endUtteranceIndex ?? range.startUtteranceIndex)];
    const startWord = startUtterance?.words?.[Number(range.startWordIndex)];
    const endWord = endUtterance?.words?.[Number(range.endWordIndex ?? range.startWordIndex)];
    if (!startWord || !endWord || endWord.endMs <= startWord.startMs) {
      throw new Error(`切片 ${item.index} 的字词删除项 ${index + 1} 引用了无效范围`);
    }
    return {
      startMs: startWord.startMs,
      endMs: endWord.endMs,
      reason: range.reason || "飞书人工终稿删除句内文字",
    };
  });
  const humanRemovals = closeManualRemovalSeams(
    words,
    [...semanticRemovals, ...wordRemovals],
    Number(cleanup.maxPauseMs ?? 1000),
  );
  return {
    ...cleanup,
    removeSourceRangesMs: [
      ...(cleanup.removeSourceRangesMs || []),
      ...humanRemovals,
    ],
    postEditSeamPolicy: {
      thresholdMs: Number(cleanup.maxPauseMs ?? 1000),
      comparison: "strictly_greater",
      keepNoSpeechMs: 0,
      humanRemovalRanges: humanRemovals.length,
      closedSeams: humanRemovals.filter(range => range.seamCleanup).length,
    },
  };
}

function sourceSeconds(milliseconds, inputSeekMs) {
  return Math.max(0, (milliseconds - inputSeekMs) / 1000).toFixed(3);
}

function escapeFilterPath(path) {
  // Windows 路径在 ffmpeg 滤镜里必须用正斜杠，且盘符冒号仍需转义，
  // 否则会被过滤器解析器二次解码导致反斜杠/冒号丢失、libass 打不开文件。
  return path.replace(/\\/g, "/").replace(/:/g, "\\:").replace(/'/g, "\\'");
}

function assFilter(assPath) {
  return `ass='${escapeFilterPath(assPath)}':fontsdir='${escapeFilterPath(BUNDLED_FONT_DIR)}'`;
}

async function resolveTeacherSticker(clip, video, assPath, sourcePath) {
  const value = clip.teacherSticker;
  if (!value) return null;
  const editor = isEditorDraft(clip);
  await verifyBriefOcclusionFile(value, PROJECT_ROOT);
  const previewFit = validatePreviewApproval(value, clip);
  if (previewFit) { verifyPreviewAss(value, assPath); verifyPreviewSource(value, sourcePath); }
  if (value.placementMode !== "per-clip-static" || Number(value.positionChanges) !== 0) {
    throw new Error(`切片 ${clip.index} 的老师介绍贴片必须全程固定且零位置变化`);
  }
  if (!String(value.evidenceFingerprint || "").match(/^[a-fA-F0-9]{64}$/)) {
    throw new Error(`切片 ${clip.index} 的老师介绍贴片缺少本视频独立审核证据指纹`);
  }
  const allowedSubtitleBands = Object.keys(STICKER_LAYOUT_POLICY.subtitleMarginRatios);
  if (!allowedSubtitleBands.includes(value.subtitleBand)
    || (!editor && value.subtitleFaceClearance !== "clear")) {
    throw new Error(`切片 ${clip.index} 的字幕没有完成逐视频独立定点`);
  }
  if (!editor && !["left", "center", "right"].includes(value.subjectPosition)) {
    throw new Error(`切片 ${clip.index} 的老师介绍贴片缺少有效人物位置判断`);
  }
  if (!["left-middle", "right-middle", "left-nearchin", "right-nearchin"]
    .includes(value.placementZone)) {
    throw new Error(`切片 ${clip.index} 的老师介绍贴片缺少逐视频固定候选位`);
  }
  const [zoneSide, zoneVertical] = value.placementZone.split("-");
  const expectedVerticalPlacement = zoneVertical === "nearchin"
    ? "nearchin" : STICKER_LAYOUT_POLICY.verticalPlacement;
  if (value.anchor !== `${zoneSide}-middle`
    || value.verticalPlacement !== expectedVerticalPlacement) {
    throw new Error(`切片 ${clip.index} 的逐视频固定候选位与实际贴片位置不一致`);
  }
  if (!editor) validateStickerLeftFirst(value);
  const assetPath = resolve(PROJECT_ROOT, String(value.assetPath || ""));
  const relativeLegacyAsset = relative(TEACHER_STICKER_DIR, assetPath);
  const relativeMaterialAsset = relative(TEACHER_MATERIAL_DIR, assetPath)
    .split("\\").join("/");
  const insideLegacyDir = Boolean(relativeLegacyAsset)
    && !relativeLegacyAsset.startsWith("..")
    && !isAbsolute(relativeLegacyAsset);
  const insideMaterialStickerDir = /^[^/]+老师素材\/贴片素材\/[A-Za-z0-9._-]+\.png$/u
    .test(relativeMaterialAsset);
  if (!insideLegacyDir && !insideMaterialStickerDir) {
    throw new Error(`切片 ${clip.index} 的老师介绍贴片越出资源目录`);
  }
  let bytes;
  try {
    bytes = await readFile(assetPath);
  } catch {
    throw new Error(`切片 ${clip.index} 缺少老师介绍贴片：${value.assetPath}`);
  }
  const sha256 = createHash("sha256").update(bytes).digest("hex");
  if (sha256.toLowerCase() !== String(value.assetSha256 || "").toLowerCase()) {
    throw new Error(`切片 ${clip.index} 的老师介绍贴片内容已变化，请重新规划布局`);
  }
  if (value.visualPolicyVersion && (value.nativeWidth !== bytes.readUInt32BE(16)
    || value.nativeHeight !== bytes.readUInt32BE(20))) {
    throw new Error(`切片 ${clip.index} 的贴片原尺寸基准与实际素材不符`);
  }
  const { width: canvasWidth, height: canvasHeight } = deliveryCanvasForVideo(video);
  const fields = Object.fromEntries(
    ["x", "y", "width", "height", "canvasWidth", "canvasHeight"]
      .map(key => [key, Number(value[key])]),
  );
  if (!Object.values(fields).every(Number.isInteger)
    || fields.width <= 0 || fields.height <= 0
    || fields.canvasWidth !== canvasWidth || fields.canvasHeight !== canvasHeight
    || fields.x < 0 || fields.y < 0
    || fields.x + fields.width > canvasWidth
    || fields.y + fields.height > canvasHeight) {
    throw new Error(`切片 ${clip.index} 的老师介绍贴片固定坐标与交付画布不匹配`);
  }
  const subtitleHeight = Math.round(Math.min(canvasWidth, canvasHeight) * 110 / 1080);
  const subtitleBottom = canvasHeight - Number(value.subtitleMarginV);
  const subtitleTop = subtitleBottom - subtitleHeight;
  const visibleFit = validateStickerVisibleFit(value);
  if (visibleFit) {
    const proof = value.visibleFitReview;
    for (const prefix of ["preview", "subtitleInk", "subtitleAss"]) {
      const evidence = await readFile(resolve(PROJECT_ROOT, proof[`${prefix}Path`]));
      if (createHash("sha256").update(evidence).digest("hex") !== proof[`${prefix}Sha256`]) {
        throw new Error("贴片可见边缘实际预检文件指纹已变");
      }
    }
    const fingerprint = createHash("sha256").update(JSON.stringify(clip.approvedSubtitles.map(x => x.text))).digest("hex");
    if (fingerprint !== proof.approvedTextFingerprint) throw new Error("贴片ASS预检与人工终稿字幕不一致");
  }
  if (!editor && value.visualPolicyVersion !== TEACHER_STICKER_VISUAL_POLICY) {
    throw new Error("贴片布局规则已过期，请重新prepare并审核");
  }
  {
    validateTeacherStickerVisualPolicy(value, clip);
  }
  if (!editor && value.subtitleBand === "lowered") {
    const proof = value.subtitleAdjustment;
    const preview = await readFile(resolve(PROJECT_ROOT, proof.previewPath));
    if (createHash("sha256").update(preview).digest("hex") !== proof.previewSha256) {
      throw new Error(`切片 ${clip.index} 的字幕下移静态预览指纹已变`);
    }
  }
  if (clip.reviewDraft && (value.subtitleBand !== "standard"
    || Number(value.subtitleMarginV) !== Math.round(canvasHeight * 0.25))
    && value.subtitleBand !== "lowered") {
    throw new Error(`切片 ${clip.index} 的审核草稿字幕优先保持原位置，下移须有静态预览证据`);
  }
  if (clip.reviewDraft?.stickerRequired && !matchesApprovedDraftStickerStyle(value)) {
    throw new Error(`切片 ${clip.index} 的贴片不符合当前素材布局，请重新预检`);
  }
  if (!visibleFit && !previewFit && Math.max(fields.y, subtitleTop)
    < Math.min(fields.y + fields.height, subtitleBottom)) {
    throw new Error(`切片 ${clip.index} 的贴片与字幕纵向安全带相交`);
  }
  if (!visibleFit && !previewFit && subtitleTop < fields.y + fields.height) {
    throw new Error(`切片 ${clip.index} 的字幕安全带必须完整位于贴片下方`);
  }
  return { ...value, ...fields, resolvedPath: assetPath };
}

async function measureRenderedTitleLine(clip, video, lineText, fontSize, measurePath) {
  // 不能直接在交付画布上量 bbox：过大的试探字号会先被画布左右裁掉，
  // bbox 随后把“裁后的宽度”误报成真实字宽，长标题会因此假通过 80% 闸门。
  const estimatedUnclippedWidth = Math.ceil(
    [...String(lineText || "")].length * fontSize * 1.6,
  );
  const measureWidth = Math.min(
    32768,
    Math.max(video.width * 3, estimatedUnclippedWidth),
  );
  if (estimatedUnclippedWidth > measureWidth) {
    throw new Error(`切片 ${clip.index} 标题行过长，无法在安全试绘画布中测量：${lineText}`);
  }
  const measureVideo = { ...video, width: measureWidth };
  const ass = captionsToAss([], measureVideo, {
    ...(clip.subtitles || {}),
    title: lineText,
    titleLines: [lineText],
    // 显式单行布局，禁止 captionsToAss 把长试绘文本按 titleMaxChars
    // 自动拆成两行；测量路径必须与正式逐行渲染完全同构。
    titleLineLayouts: [{
      text: lineText,
      fontSize,
      x: measureWidth / 2,
      y: video.height / 2,
    }],
    titleHighlightPhrase: "",
    titleFontSize: fontSize,
    durationMs: 1000,
  });
  await writeFile(measurePath, ass, "utf-8");
  const filter = `${assFilter(measurePath)},bbox=min_val=20`;
  const { stderr } = await execFileAsync(process.env.FFMPEG_BIN || "ffmpeg", [
    "-hide_banner", "-loglevel", "info",
    "-f", "lavfi", "-i", `color=c=black:s=${measureWidth}x${video.height}:r=5:d=1`,
    "-vf", filter,
    "-frames:v", "5", "-f", "null", "-",
  ], { maxBuffer: MAX_BUFFER });
  const matches = [...String(stderr || "").matchAll(
    /bbox_\d+[^\n]*\bw:(\d+)\s+h:(\d+)/g,
  )];
  const width = Number(matches.at(-1)?.[1] || 0);
  const height = Number(matches.at(-1)?.[2] || 0);
  if (!width || !height) {
    throw new Error(`切片 ${clip.index} 无法测量标题行真实尺寸：${lineText}`);
  }
  if (width >= measureWidth - 4) {
    throw new Error(`切片 ${clip.index} 标题试绘仍触及测量画布边缘：${lineText}`);
  }
  return { width, height, measureCanvasWidth: measureWidth };
}

async function resolveMeasuredTitleLayout(clip, video, measureDir, indexLabel) {
  if (titleDisabled(clip.title)) return null;
  const title = String(clip.title || clip.coreViewpoint || "").trim();
  const titleLines = Array.isArray(clip.titleLines)
    ? clip.titleLines.map(line => String(line || "").trim()).filter(Boolean)
    : [];
  if (!titleLines.length || titleLines.length > 2 || titleLines.join("") !== title) {
    throw new Error(`切片 ${clip.index} 缺少可还原飞书标题的1~2行语义布局`);
  }
  const visibleTitleLength = Array.from(title.replace(/[\s，。！？、；：,.!?;:‘’“”'"()\[\]【】《》…—~·]+/gu, "")).length;
  const requiredLines = video.width >= video.height || visibleTitleLength <= 8 ? 1 : 2;
  if (titleLines.length !== requiredLines) {
    throw new Error(`切片 ${clip.index} 标题有${visibleTitleLength}个有效字符，当前画幅必须是${requiredLines}行；请先完成标题布局`);
  }
  if (clip.subtitles?.measureTitleWidth === false) return null;
  const ratio = Number(clip.subtitles?.titleWidthRatio || 0.8);
  const targetWidth = video.width * ratio;
  const probeFontSize = Math.round(100 * Math.min(video.width, video.height) / 1080);
  // 标题门禁约束的是画布宽度，因此字号上限也必须按宽度缩放。
  // 若按短边缩放，同一版式在横屏画布上会永远达不到 80% 目标宽度。
  const maxFontSize = Math.max(
    probeFontSize,
    Math.round(360 * video.width / 1080),
  );
  const tolerancePx = Math.max(6, Math.round(video.width * 0.01));
  const reviewedSizes = clip.subtitles?.titleLineFontSizes;
  const reviewedRatios = clip.subtitles?.titleLineWidthRatios;
  if (reviewedSizes !== undefined && (!clip.titleSizeReview || !Array.isArray(reviewedSizes)
    || reviewedSizes.length !== titleLines.length
    || reviewedSizes.some(size => !Number.isInteger(size) || size < 1 || size > maxFontSize))) {
    throw new Error("已确认的逐行标题字号参数无效");
  }
  if (reviewedRatios !== undefined && (!clip.titleSizeReview || !Array.isArray(reviewedRatios)
    || reviewedRatios.length !== titleLines.length
    || reviewedRatios.some(value => !Number.isFinite(Number(value))
      || Number(value) <= 0 || Number(value) > 0.8))) {
    throw new Error("已确认的逐行标题宽度参数无效");
  }
  const measuredLines = [];
  for (let lineIndex = 0; lineIndex < titleLines.length; lineIndex += 1) {
    const lineText = titleLines[lineIndex];
    const lineTargetWidth = video.width * Number(reviewedRatios?.[lineIndex] ?? ratio);
    const measurePath = join(
      measureDir, `title-measure-${indexLabel}-${lineIndex + 1}.ass`);
    let fontSize = reviewedSizes?.[lineIndex] ?? probeFontSize;
    let measured = await measureRenderedTitleLine(
      clip, video, lineText, fontSize, measurePath);
    // 每一行独立做最多四轮比例校准，不能用最长行的字号反推另一行。
    for (let iteration = 0; iteration < 4; iteration += 1) {
      if (reviewedSizes) break;
      if (Math.abs(measured.width - lineTargetWidth) <= 2) break;
      const next = Math.max(1, Math.min(
        maxFontSize,
        Math.round(fontSize * lineTargetWidth / measured.width),
      ));
      if (next === fontSize) break;
      fontSize = next;
      measured = await measureRenderedTitleLine(
        clip, video, lineText, fontSize, measurePath);
    }
    if (Math.abs(measured.width - lineTargetWidth) > tolerancePx) {
      throw new Error(
        `切片 ${clip.index} 标题第${lineIndex + 1}行实测宽度 ${measured.width}px，未达到目标 ${Math.round(lineTargetWidth)}±${tolerancePx}px`,
      );
    }
    measuredLines.push({
      text: lineText,
      fontSize,
      measuredWidth: measured.width,
      measuredHeight: measured.height,
      measureCanvasWidth: measured.measureCanvasWidth,
      targetWidth: Math.round(lineTargetWidth),
      measuredRatio: Number((measured.width / video.width).toFixed(4)),
      measureFile: measurePath,
    });
  }
  const blockTop = Math.round(
    Number(clip.subtitles?.titleMarginV || 105) * video.height / 1080);
  const lineGap = Math.round(
    Number(clip.subtitles?.titleLineGap || 18)
      * Math.min(video.width, video.height) / 1080);
  let y = blockTop;
  for (const line of measuredLines) {
    line.x = Math.round(video.width / 2);
    line.y = y;
    y += line.measuredHeight + lineGap;
  }
  return {
    policy: reviewedSizes ? "user-approved-title-size-preview-v1" : "semantic-lines-independent-libass-80",
    lines: measuredLines,
    lineGap,
    blockTop,
    blockBottom: y - lineGap,
    canvasWidth: video.width,
    canvasHeight: video.height,
    highlightPhrase: String(clip.titleHighlightPhrase || ""),
    targetWidth: Math.round(targetWidth),
    targetRatio: ratio,
    targetLineRatios: reviewedRatios || titleLines.map(() => ratio),
    tolerancePx,
  };
}

function validateLayoutAudit(clip, captions, titleLayout) {
  const maxChars = Number(clip.subtitles?.maxCharsPerLine || 13);
  const maxLines = Number(clip.subtitles?.maxLines || 1);
  const lengths = captions.map(caption => String(caption.text || "").replace(/\s+/g, "").length);
  const overflowIndexes = lengths
    .map((length, index) => ({ length, index }))
    .filter(item => item.length > maxChars * maxLines);
  const invalidTimeIndexes = captions
    .map((caption, index) => ({ caption, index }))
    .filter(({ caption, index }) => (
      !Number.isFinite(caption.startMs)
      || !Number.isFinite(caption.endMs)
      || caption.endMs <= caption.startMs
      || (index > 0 && caption.startMs < captions[index - 1].startMs)
    ))
    .map(item => item.index);
  const overlapIndexes = captions
    .slice(0, -1)
    .map((caption, index) => ({
      index,
      overlapMs: Number(caption.endMs) - Number(captions[index + 1].startMs),
    }))
    .filter(item => item.overlapMs > 0);
  if (maxLines !== 1) throw new Error(`切片 ${clip.index} 当前生产字幕必须固定为单行`);
  if (overflowIndexes.length) {
    throw new Error(`切片 ${clip.index} 有字幕超过单行${maxChars}字容量`);
  }
  if (invalidTimeIndexes.length) {
    throw new Error(`切片 ${clip.index} 字幕时间轴倒序或越界：${invalidTimeIndexes.join(",")}`);
  }
  if (overlapIndexes.length) {
    throw new Error(
      `切片 ${clip.index} 存在字幕时间重叠：${overlapIndexes.map(item => `${item.index}(${item.overlapMs}ms)`).join(",")}`,
    );
  }
  if (titleDisabled(clip.title)) {
    if (titleLayout) throw new Error(`切片 ${clip.index} 已关闭标题但仍生成标题审计`);
    return {
      status: "passed",
      title: { status: "disabled" },
      subtitles: {
        fontSize: Number(clip.subtitles?.fontSize || 85),
        maxLines,
        maxCharsPerEvent: maxChars,
        eventCount: captions.length,
        maxVisibleChars: Math.max(...lengths, 0),
        overflowEvents: overflowIndexes.length,
        invalidTimeEvents: invalidTimeIndexes.length,
        overlapEvents: overlapIndexes.length,
        splitPolicy: "短语气词并入相邻语义；标点 > 中文词边界 > 逐字停顿；事件零重叠",
      },
    };
  }
  if (!titleLayout) throw new Error(`切片 ${clip.index} 缺少标题真实宽度审计`);
  if (!Array.isArray(titleLayout.lines) || !titleLayout.lines.length) {
    throw new Error(`切片 ${clip.index} 缺少逐行标题宽度审计`);
  }
  if (titleLayout.lines.some(line => Math.abs(
    Number(line.measuredWidth) - Number(line.targetWidth)
  ) > Number(titleLayout.tolerancePx))) {
    throw new Error(`切片 ${clip.index} 至少一行标题未达到已配置的目标宽度`);
  }
  const highlightPhrase = String(clip.titleHighlightPhrase || "");
  const highlightLines = titleLayout.lines.filter(
    line => String(line.text || "").includes(highlightPhrase));
  if (!highlightPhrase || highlightLines.length !== 1) {
    throw new Error(`切片 ${clip.index} 标题标黄词没有完整落在唯一一行`);
  }
  const safeTitleBottom = videoSafeTitleBottom(clip, titleLayout);
  if (titleLayout.blockBottom > safeTitleBottom) {
    const lineSummary = titleLayout.lines
      .map(line => `${line.fontSize}px/${line.measuredHeight}px`)
      .join(", ");
    throw new Error(
      `切片 ${clip.index} 标题块超出顶部安全区：bottom=${titleLayout.blockBottom}px，`
      + `safeBottom=${safeTitleBottom}px，lines=${lineSummary}`,
    );
  }
  return {
    status: "passed",
    title: titleLayout,
    subtitles: {
      fontSize: Number(clip.subtitles?.fontSize || 85),
      maxLines,
      maxCharsPerEvent: maxChars,
      eventCount: captions.length,
      maxVisibleChars: Math.max(...lengths, 0),
      overflowEvents: overflowIndexes.length,
      invalidTimeEvents: invalidTimeIndexes.length,
      overlapEvents: overlapIndexes.length,
      splitPolicy: "短语气词并入相邻语义；标点 > 中文词边界 > 逐字停顿；事件零重叠",
    },
  };
}

function videoSafeTitleBottom(clip, titleLayout) {
  const canvasWidth = Number(titleLayout.canvasWidth || 1080);
  const canvasHeight = Number(titleLayout.canvasHeight || 1920);
  const defaultRatio = canvasWidth > canvasHeight ? 0.5 : 0.38;
  return Number(
    clip.subtitles?.titleSafeBottom
      || Math.round(canvasHeight * defaultRatio)
  );
}

export function buildFilterGraph(editPlan, clip, video, assPath, teacherSticker = null,
                                 { audioOnly = false, compact = null } = {}) {
  const filters = [];
  const audioFilters = [];
  const deliveryCanvas = deliveryCanvasForVideo(video);
  const draftInputs = new Map();
  {
    const indexes = editPlan.timeline.map((segment, index) => segment.kind === "transition" ? null : index)
      .filter(index => index !== null);
    indexes.forEach((index, inputIndex) => draftInputs.set(index, inputIndex));
  }
  const hookSegments = editPlan.timeline.filter(segment => segment.kind === "hook");
  const bodySegments = editPlan.timeline.filter(segment => segment.kind === "body");
  const hookLast = hookSegments.at(-1);
  const bodyFirst = bodySegments[0];
  const bodyLast = bodySegments.at(-1);
  const fadeDuration = 0.12;
  const seamFadeDuration = Math.max(
    0,
    Number(clip.cleanup?.seamSmoothing?.audioFadeMs ?? 20) / 1000,
  );
  let plannedStartMs = 0;

  editPlan.timeline.forEach((segment, index) => {
    const videoLabel = `v${index}`;
    const audioLabel = `a${index}`;
    if (segment.kind === "transition") {
      const duration = (segment.durationMs / 1000).toFixed(3);
      filters.push(
        `color=c=black:s=${deliveryCanvas.width}x${deliveryCanvas.height}:r=${video.fps.toFixed(3)}:d=${duration},format=yuv420p,setsar=1,settb=AVTB,setpts=PTS+${(plannedStartMs / 1000).toFixed(6)}/TB[${videoLabel}]`,
      );
      audioFilters.push(
        `anullsrc=r=${video.sampleRate}:cl=${video.channelLayout},atrim=duration=${duration},aformat=sample_fmts=fltp:sample_rates=${video.sampleRate}:channel_layouts=${video.channelLayout}[${audioLabel}]`,
      );
    } else {
      const start = "0.000";
      const end = (segment.durationMs / 1000).toFixed(3);
      const duration = segment.durationMs / 1000;
      // 注意：不能在单段上加 fps 滤镜——源是 VFR 时，CFR 化的段塞进 concat
      // 会把输出时长放大（实测 149s 计划 → 730s 成片）；统一放到 concat 之后转 CFR。
      const videoEffects = [
        `scale=${deliveryCanvas.width}:${deliveryCanvas.height}`,
        `trim=start=${start}:end=${end}`,
        "setpts=PTS-STARTPTS",
        "format=yuv420p",
        "setsar=1",
      ];
      const audioEffects = [
        `atrim=start=${start}:end=${end}`,
        "asetpts=PTS-STARTPTS",
        `aformat=sample_fmts=fltp:sample_rates=${video.sampleRate}:channel_layouts=${video.channelLayout}`,
      ];
      // A visual dip can span 120 ms. Applying that envelope to speech
      // made the last syllable of a hook disappear before the body began.
      if (clip.cleanup?.autoSplice) {
        if (segment === hookLast) {
          videoEffects.push(`fade=t=out:st=${Math.max(0, duration - fadeDuration).toFixed(3)}:d=${fadeDuration}`);
        }
        if (segment === bodyFirst && hookSegments.length) {
          videoEffects.push(`fade=t=in:st=0:d=${fadeDuration}`);
        }
        const ramp = Math.min(duration / 2, seamFadeDuration);
        audioEffects.push(`afade=t=in:st=0:d=${ramp.toFixed(4)}`,
          `afade=t=out:st=${(duration - ramp).toFixed(4)}:d=${ramp.toFixed(4)}`);
      } else {
        if (segment === hookLast) {
          videoEffects.push(`fade=t=out:st=${Math.max(0, duration - fadeDuration).toFixed(3)}:d=${fadeDuration}`);
          audioEffects.push(`afade=t=out:st=${Math.max(0, duration - fadeDuration).toFixed(3)}:d=${fadeDuration}`);
        }
        if (segment === bodyFirst && hookSegments.length) {
          videoEffects.push(`fade=t=in:st=0:d=${fadeDuration}`);
          audioEffects.push(`afade=t=in:st=0:d=${fadeDuration}`);
        }
        if (segment.kind === "body" && seamFadeDuration > 0) {
          const safeSeamFade = Math.min(seamFadeDuration, duration / 2);
          if (segment !== bodyFirst) {
            audioEffects.push(`afade=t=in:st=0:d=${safeSeamFade.toFixed(3)}`);
          }
          if (segment !== bodyLast) {
            audioEffects.push(
              `afade=t=out:st=${Math.max(0, duration - safeSeamFade).toFixed(3)}:d=${safeSeamFade.toFixed(3)}`,
            );
          }
        }
      }
      videoEffects.push('settb=AVTB',`setpts=PTS+${(plannedStartMs / 1000).toFixed(6)}/TB`);
      filters.push(`[${draftInputs.get(index)}:v]${videoEffects.join(",")}[${videoLabel}]`);
      audioFilters.push(`[${draftInputs.get(index)}:a]${audioEffects.join(",")}[${audioLabel}]`);
    }
    plannedStartMs += segment.durationMs;
  });

  // Joint A/V concat pads every cut to the longer stream. Assemble video at
  // exact planned timestamps, and concatenate sample-trimmed audio separately.
  filters.push(editPlan.timeline.map((_,i)=>`[v${i}]`).join('')
    + `interleave=nb_inputs=${editPlan.timeline.length}:duration=longest[vcat]`);
  const mask = compact?.cuts.length ? compactFilters(compact) : null;
  audioFilters.push(editPlan.timeline.map((_,i)=>`[a${i}]`).join('')
    + `concat=n=${editPlan.timeline.length}:v=0:a=1` + (mask ? "," + mask.audio : "") + "[aout]");
  if (audioOnly) return audioFilters.join(";");
  filters.push(...audioFilters);
  // concat 之后：scale 到 1080p 降低内存占用（4K 源每帧 12MB，1080p 仅 3MB），再转 CFR
  const scaleFilter = `scale=${deliveryCanvas.width}:${deliveryCanvas.height}`;
  // A seek can leave the final decoded frame slightly short. Pad only the
  // combined CFR picture, never each cut or the sticker, and keep audio intact.
  const fps = video.fps.toFixed(3);
  const endFrames = Math.max(1, Math.round(plannedStartMs * Number(fps) / 1000));
  const tail = clip.cleanup?.shortPauseAudit?.count > 0
    ? `,tpad=stop_mode=clone:stop=3,trim=end_frame=${endFrames}` : "";
  const cadence = mask ? mask.video : `fps=${fps}${tail}`;
  filters.push(`[vcat]${clip.reviewDraft ? "" : scaleFilter + ","}${cadence}[vscaled]`);
  let videoLabel = "vscaled";
  if (teacherSticker) {
    // Decode one PNG frame and let overlay retain it. Expanding the still into
    // a full-duration tpad/fps stream can queue thousands of RGBA frames while
    // interleave/concat is waiting for other inputs (observed OOM on input #29).
    filters.push(
      `[${draftInputs.size}:v]scale=${teacherSticker.width}:${teacherSticker.height},format=rgba[teachersticker]`,
    );
    filters.push(
      `[${videoLabel}][teachersticker]overlay=x=${teacherSticker.x}:y=${teacherSticker.y}:eof_action=repeat:repeatlast=1[vsticker]`,
    );
    videoLabel = "vsticker";
  }
  if (assPath) {
    // The sticker is below ASS so titles and captions always remain readable.
    filters.push(`[${videoLabel}]${assFilter(assPath)}[vout]`);
  } else {
    filters.push(`[${videoLabel}]null[vout]`);
  }
  return filters.join(";");
}

export function buildDraftInputArguments(editPlan, clip, videoPath, inputSeekSeconds) {
  // Independent seeked inputs keep a late hook from forcing concat to retain
  // all earlier body frames. Each input starts at its own segment, near PTS 0.
  return editPlan.timeline.filter(segment => segment.kind !== "transition").flatMap(segment => [
    "-ss", String(inputSeekSeconds + Number(sourceSeconds(segment.sourceStartMs, clip.startMs))),
    "-t", String(segment.durationMs / 1000), "-threads", "2", "-i", videoPath,
  ]);
}

export async function previewDbs(clipMedia, clip, editPlan, tempDir) {
  const audio = join(tempDir, "dbs-preview.m4a");
  const graph = buildFilterGraph(editPlan, clip, clipMedia.video, null, null, {audioOnly:true});
  await execFileAsync(process.env.FFMPEG_BIN || "ffmpeg", [
    "-nostdin", "-y", "-loglevel", "error", "-filter_complex_threads", "1",
    ...buildDraftInputArguments(editPlan, clip, clipMedia.path, clipMedia.inputSeekSeconds),
    "-filter_complex", graph, "-map", "[aout]", "-c:a", "aac", "-b:a", "128k", audio,
  ], {timeout: 600000, maxBuffer: MAX_BUFFER});
  return analyzeCompact(audio, clipMedia.video.fps, editPlan.outputDurationMs);
}

async function render(videoPath, outputPath, clip, editPlan, video, assPath,
                      teacherSticker = null, inputSeekSeconds = clip.start, compact = null) {
  const filterGraph = buildFilterGraph(
    editPlan, clip, video, assPath, teacherSticker, {compact});
  // 长片段渲染很慢（HEVC 4K 源实测约 12x 实时，305s 成片需 ~60min）：
  // 固定 30 分钟硬超时会杀掉仍在编码的 ffmpeg，留下 moov 缺失的残文件。
  // 按成片总时长动态估算：下限 30 分钟，超出部分 20x 实时 + 10 分钟余量。
  const clipSeconds =
    editPlan.timeline.reduce((sum, seg) => sum + (seg.durationMs || 0), 0) / 1000;
  const renderTimeoutMs = Math.max(30 * 60 * 1000, Math.round(clipSeconds * 20 + 600) * 1000);
  try {
  const inputArgs = buildDraftInputArguments(editPlan, clip, videoPath, inputSeekSeconds);
  if (teacherSticker) {
    // PNG 只需解码一帧；overlay 会复用最后一帧直到主视频结束。
    // 使用 -loop 1 会在主视频为晚段高光预解码时不断灌入 PNG 帧，最终让
    // framesync 的次输入队列无限堆积（out_0_1 buffers queued）。
    inputArgs.push("-i", teacherSticker.resolvedPath);
  }
  let graphArgs = ["-filter_complex", filterGraph];
  if (compact && process.platform === "win32" && process.env.FFMPEG_BIN) {
    // The bundled Windows FFmpeg accepts file-based graphs. Repeating the
    // mask inline for both streams can exceed the Windows command-line limit.
    const script = join(dirname(assPath || outputPath), "dbs-" + clip.index + ".ffgraph");
    await writeFile(script, filterGraph, "utf8");
    graphArgs = ["-filter_complex_script", script];
  }
  await execFileAsync(process.env.FFMPEG_BIN || "ffmpeg", [
    "-y", "-loglevel", "warning",
    "-filter_complex_threads", "1",
    ...inputArgs,
    ...graphArgs,
    "-map", "[vout]",
    "-map", "[aout]",
    "-c:v", "libx264",
    "-threads", "2",
    ...(clip.reviewDraft ? ["-preset", "veryfast"] : []),
    "-profile:v", "high",
    "-b:v", clip.reviewDraft ? "1200k" : "2800k",
    "-pix_fmt", "yuv420p",
    "-c:a", "aac",
    "-b:a", compact?.cuts.length ? "192k" : "128k",
    "-movflags", "+faststart",
    outputPath,
  ], { timeout: renderTimeoutMs, maxBuffer: MAX_BUFFER });
  } catch (err) {
    console.error(`[渲染失败] ${clip.title}: ${err.message}`);
    throw err;
  }
}

async function renderPlan(temporaryAssDir) {
  const options = parseArgs(process.argv.slice(2));
  const videoPath = resolve(options.video);
  // 默认输出到 out/<videoName>/（去掉 -v2/-v3 等版本后缀）
  const videoName = basename(videoPath, extname(videoPath)).replace(/-v\d+$/, "");
  const defaultOutput = join(process.cwd(), "out", videoName);
  const outputDir = resolve(options.output || defaultOutput);
  const subtitleDir = join(outputDir, "subtitles");
  const payload = JSON.parse(await readFile(resolve(options.transcript), "utf-8"));
  const plan = validateSemanticPlan(JSON.parse(await readFile(resolve(options.plan), "utf-8")));
  validateReviewDraftPlan(plan, options["review-draft"]);
  const formalPreview = options["formal-preview"] === "true";
  if (formalPreview && (options["review-draft"]
    || plan.some(clip => clip.strictHumanBoundaries !== true
      || !Array.isArray(clip.approvedSubtitles) || !clip.approvedSubtitles.length))) {
    throw new Error("--formal-preview 需要当前人工终稿批准计划，不能用草稿或未批准字幕");
  }
  const planOnly = options["plan-only"] === "true" || formalPreview;
  if (options["plan-only"] === "true" && options["review-draft"] !== "720p") {
    throw new Error("--plan-only 仅用于720P草稿静态预检，不能代替正式制作");
  }
  const utterances = readSourceUtterances(payload);
  const spoken = spokenUtterances(utterances);
  const words = allTimedWords(utterances);
  const video = await probeVideo(videoPath);
  if (video.frameRateAudit.source !== "avg_frame_rate") {
    console.warn(
      `[媒体探测] avg_frame_rate=${video.frameRateAudit.average} 不可信，`
      + `使用 ${video.frameRateAudit.fps}fps (${video.frameRateAudit.source})`,
    );
  }
  const concatSegments = await resolveConcatSegments(videoPath, video);
  const transcriptRows = spoken.map(row => ({
    start: row.startMs / 1000,
    end: row.endMs / 1000,
    text: row.text,
  }));
  const semanticClips = resolveSemanticSelections(plan, utterances);
  const clips = semanticClips.flatMap(clip => {
    if (clip.wholeSourceRange) {
      const { startMs, endMs } = clip.wholeSourceRange;
      if (concatSegments.length || endMs !== Math.round(video.duration * 1000)
        || clip.startUtteranceIndex !== 0 || clip.endUtteranceIndex !== utterances.length - 1
        || clip.start < 0 || Math.round(clip.end * 1000) > endMs) {
        throw new Error(`切片 ${clip.index} 的完整口播时间轴与原片不一致`);
      }
      return [{
        ...clip,
        semanticStart: clip.start,
        semanticEnd: clip.end,
        start: 0,
        end: endMs / 1000,
        startMs,
        endMs,
        duration: endMs / 1000,
        boundaryPadding: { beforeMs: 0, afterMs: 0 },
      }];
    }
    if (clip.strictHumanBoundaries) {
      const original = [Math.round(clip.start * 1000), Math.round(clip.end * 1000)];
      const splice = clip.cleanup?.autoSplice;
      const [startMs, endMs] = splice?.bodyMs ?? original;
      if (splice) {
        const mediaEnd = concatSegments.length ? concatSegments.at(-1).timelineEndMs : Math.round(video.duration * 1000);
        const invalid = [startMs, endMs].some((value, i) => value !== original[i] && (
          !Number.isInteger(value) || Math.abs(value - original[i]) > 340 ||
          !splice.edges?.some(e => e.part === "body" && e.edge === (i ? "end" : "start")
            && e.wasMs === original[i] && e.nowMs === value)
        ));
        if (invalid || startMs < 0 || startMs > original[0] || endMs < original[1]
          || (endMs !== original[1] && endMs > mediaEnd)) {
          throw new Error(`切片 ${clip.index} 缺少有效的原音字界复核`);
        }
      }
      return [{
        ...clip,
        semanticStart: clip.start,
        semanticEnd: clip.end,
        start: startMs / 1000,
        end: endMs / 1000,
        startMs,
        endMs,
        duration: (endMs - startMs) / 1000,
        boundaryPadding: { beforeMs: original[0] - startMs, afterMs: endMs - original[1] },
      }];
    }
    const mediaDuration = concatSegments.length
      ? concatSegments.at(-1).timelineEndMs / 1000
      : video.duration;
    return applyBoundaryPadding([clip], transcriptRows, mediaDuration);
  });

  await mkdir(outputDir, { recursive: true });
  await mkdir(subtitleDir, { recursive: true });
  const resolvedPlans = [];

  for (const clip of clips) {
    const bodyRange = { startMs: clip.startMs, endMs: clip.endMs };
    const cleanupConfig = resolveCleanupConfig(clip, utterances, words);
    const cleanup = clip.cleanup?.enabled === false
      ? { config: {}, wordsInspected: 0, removals: [], totalRemovedMs: 0 }
      : buildCleanupPlan(words, bodyRange, cleanupConfig);
    const hookResolution = resolveHook(clip, utterances, bodyRange, cleanup.removals);
    const hookRange = hookResolution.range;
    const editPlan = buildEditTimeline({
      bodyRange,
      hookRange,
      removals: cleanup.removals,
      minKeptSpanMs: cleanupConfig.minKeptSpanMs,
      transitionDurationMs: Number(clip.transition?.durationMs ?? 0),
    });
    validateEditTimeline(editPlan);

    const subtitleRows = options["review-draft"] === "720p" ? clip.draftSubtitles : clip.approvedSubtitles;
    const hasApprovedSubtitles = Array.isArray(subtitleRows);
    const mappedWords = hasApprovedSubtitles
      ? mapApprovedSubtitlesToOutput(
        subtitleRows, utterances, editPlan.timeline, clip.subtitleCorrections || [],
      )
      : mapWordsToOutput(utterances, editPlan.timeline, clip.subtitleCorrections || []);
    const subtitleIntegrityAudit = hasApprovedSubtitles
      ? validateApprovedSubtitleCompleteness(subtitleRows, mappedWords)
      : { status: "not-applicable", checkedUtterances: 0, rows: [] };
    let captions = groupCaptions(mappedWords, clip.subtitles || {});

    // 历史批次兼容；正式批准计划已经直接由 approvedSubtitles 生成时间轴字幕。
    const editedCaptions = hasApprovedSubtitles ? null : parseEditedContent(clip.editedContent);
    if (editedCaptions) {
      // 用编辑后的文本替换原字幕文本，但保留原时间轴
      const originalTexts = captions.map(c => c.text);
      const editedTexts = editedCaptions.map(c => c.text);
      // 如果行数相同，直接替换文本
      if (editedTexts.length === captions.length) {
        captions = captions.map((cap, i) => ({
          ...cap,
          text: editedTexts[i],
        }));
      } else {
        // 如果行数不同，按时间戳匹配替换
        for (const edited of editedCaptions) {
          const matchingCap = captions.find(cap =>
            Math.abs(cap.startMs - edited.startMs) < 1000
          );
          if (matchingCap) {
            matchingCap.text = edited.text;
          }
        }
      }
    }

    const clipMedia = resolveClipMedia(clip, videoPath, video, concatSegments);
    if (!clipMedia.video) clipMedia.video = await probeVideo(clipMedia.path);
    const clipVideo = clipMedia.video;
    const compact = !planOnly && clip.cleanup?.dbsCompact && clip.cleanup?.autoSplice
        && !clip.reviewDraft && !clip.wholeSourceRange
      ? await previewDbs(clipMedia, clip, editPlan, temporaryAssDir) : null;
    let finalPlan = editPlan;
    if (compact) {
      const mapped = compactTimeline(editPlan, captions, compact);
      finalPlan = mapped.plan;
      captions = mapped.captions;
      validateEditTimeline(finalPlan);
      cleanup.dbsCompactAudit = compact;
      console.log(`[DBS] D${clip.index} 压缩 ${compact.cuts.length} 处，共 ${compact.removedFrames} 帧`);
    }
    if (options["review-draft"] === "720p") clipVideo.reviewDraftShortSide = 720;
    // ASS is applied after the scale filter, so its PlayRes and every ASS
    // coordinate must use the post-scale delivery canvas, never source media.
    const deliveryCanvas = deliveryCanvasForVideo(clipVideo);
    const indexLabel = String(clip.index).padStart(2, "0");
    const titleLayout = await resolveMeasuredTitleLayout(
      clip, deliveryCanvas, temporaryAssDir, indexLabel);
    const layoutAudit = validateLayoutAudit(clip, captions, titleLayout);
    const ass = captionsToAss(captions, deliveryCanvas, {
      ...(clip.subtitles || {}),
      // 字幕固定字号 85px（1080短边基准），每个时间轴事件固定单行
      fontSize: clip.subtitles?.fontSize || 85,
      title: titleDisabled(clip.title) ? "" : (clip.title || clip.coreViewpoint),
      titleLines: clip.titleLines,
      titleLineLayouts: titleLayout?.lines,
      titleHighlightPhrase: clip.titleHighlightPhrase,
      durationMs: finalPlan.outputDurationMs,
      keywords: clip.keywords || [],
      highlightColor: clip.subtitles?.highlightColor,
    });
    // 字幕文件用纯 ASCII 索引名（libass 安全要求）；视频文件用「序号_高光点」中文名。
    // libass 的 fopen 在 Windows 走窄字符 API，打不开含非 ASCII 字符的路径；
    // 输出目录含中文时，把 .ass 落到系统临时目录的 ASCII 路径再烧录。
    let assPath = join(subtitleDir, `${indexLabel}.ass`);
    if (/[^\x00-\x7f]/.test(assPath)) {
      assPath = join(temporaryAssDir, `${indexLabel}.ass`);
    }
    // 优先用飞书标题作为文件名（完全匹配表格）
    const outputName = `${indexLabel}_${displayName(clip.feishuTitle || clip.title)}`;
    const videoFile = join(outputDir, `${outputName}.mp4`);
    await writeFile(assPath, ass, "utf-8");
    const teacherSticker = await resolveTeacherSticker(clip, clipVideo, assPath, videoPath);
    if (!planOnly) {
      await render(
        clipMedia.path, videoFile, clip, editPlan, clipVideo,
        captions.length ? assPath : null, teacherSticker, clipMedia.inputSeekSeconds, compact);
    }

    resolvedPlans.push({
      ...clip,
      hook: hookRange,
      hookAudit: hookResolution.audit,
      cleanup,
      editPlan: finalPlan,
      captions,
      titleLayout,
      layoutAudit,
      subtitleIntegrityAudit,
      sourceFrameRateAudit: clipVideo.frameRateAudit,
      sourceMediaAudit: clipMedia.audit,
      deliveryCanvas,
      teacherSticker: teacherSticker
        ? { ...teacherSticker, resolvedPath: undefined }
        : null,
      subtitleFile: assPath,
      videoFile: planOnly ? null : videoFile,
      previewOnly: planOnly,
    });
  }

  await writeFile(join(outputDir, "edit-plans.json"), JSON.stringify(resolvedPlans, null, 2), "utf-8");
  await writeFile(join(outputDir, "resolved-clips.json"), JSON.stringify(clips, null, 2), "utf-8");
  console.log(`完成：${outputDir}`);
}

async function main() {
  const temporaryAssDir = await mkdtemp(join(tmpdir(), "newcut-ass-"));
  try {
    await renderPlan(temporaryAssDir);
  } finally {
    await rm(temporaryAssDir, { recursive: true, force: true });
  }
}

if (resolve(process.argv[1] || "") === fileURLToPath(import.meta.url)) {
  main().catch(error => {
    console.error(error.message || error);
    process.exit(1);
  });
}
