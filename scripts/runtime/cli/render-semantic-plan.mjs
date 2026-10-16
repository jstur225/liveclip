#!/usr/bin/env node
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { basename, dirname, extname, isAbsolute, join, relative, resolve } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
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

async function resolveTeacherSticker(clip, video) {
  const value = clip.teacherSticker;
  if (!value) return null;
  if (value.placementMode !== "per-clip-static" || Number(value.positionChanges) !== 0) {
    throw new Error(`切片 ${clip.index} 的老师介绍贴片必须全程固定且零位置变化`);
  }
  if (!["left", "center", "right"].includes(value.subjectPosition)) {
    throw new Error(`切片 ${clip.index} 的老师介绍贴片缺少有效人物位置判断`);
  }
  const expectedAnchor = value.subjectPosition === "left"
    ? "right-middle"
    : "left-middle";
  if (value.anchor !== expectedAnchor) {
    throw new Error(`切片 ${clip.index} 的老师介绍贴片没有固定在人物反侧`);
  }
  const assetPath = resolve(PROJECT_ROOT, String(value.assetPath || ""));
  const relativeAsset = relative(TEACHER_STICKER_DIR, assetPath);
  if (!relativeAsset || relativeAsset.startsWith("..") || isAbsolute(relativeAsset)) {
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
  const isPortrait = video.height > video.width;
  const canvasWidth = isPortrait ? 1080 : 1920;
  const canvasHeight = isPortrait ? 1920 : 1080;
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
  if (titleDisabled(clip.title) || clip.subtitles?.measureTitleWidth === false) return null;
  const title = String(clip.title || clip.coreViewpoint || "").trim();
  const titleLines = Array.isArray(clip.titleLines)
    ? clip.titleLines.map(line => String(line || "").trim()).filter(Boolean)
    : [];
  if (!titleLines.length || titleLines.length > 2 || titleLines.join("") !== title) {
    throw new Error(`切片 ${clip.index} 缺少可还原飞书标题的1~2行语义布局`);
  }
  const ratio = Number(clip.subtitles?.titleWidthRatio || 0.8);
  const targetWidth = video.width * ratio;
  const probeFontSize = Math.round(100 * Math.min(video.width, video.height) / 1080);
  const maxFontSize = Math.round(360 * Math.min(video.width, video.height) / 1080);
  const tolerancePx = Math.max(6, Math.round(video.width * 0.01));
  const measuredLines = [];
  for (let lineIndex = 0; lineIndex < titleLines.length; lineIndex += 1) {
    const lineText = titleLines[lineIndex];
    const measurePath = join(
      measureDir, `title-measure-${indexLabel}-${lineIndex + 1}.ass`);
    let fontSize = probeFontSize;
    let measured = await measureRenderedTitleLine(
      clip, video, lineText, fontSize, measurePath);
    // 每一行独立做最多四轮比例校准，不能用最长行的字号反推另一行。
    for (let iteration = 0; iteration < 4; iteration += 1) {
      if (Math.abs(measured.width - targetWidth) <= 2) break;
      const next = Math.max(1, Math.min(
        maxFontSize,
        Math.round(fontSize * targetWidth / measured.width),
      ));
      if (next === fontSize) break;
      fontSize = next;
      measured = await measureRenderedTitleLine(
        clip, video, lineText, fontSize, measurePath);
    }
    if (Math.abs(measured.width - targetWidth) > tolerancePx) {
      throw new Error(
        `切片 ${clip.index} 标题第${lineIndex + 1}行实测宽度 ${measured.width}px，未达到目标 ${Math.round(targetWidth)}±${tolerancePx}px`,
      );
    }
    measuredLines.push({
      text: lineText,
      fontSize,
      measuredWidth: measured.width,
      measuredHeight: measured.height,
      measureCanvasWidth: measured.measureCanvasWidth,
      targetWidth: Math.round(targetWidth),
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
    policy: "semantic-lines-independent-libass-80",
    lines: measuredLines,
    lineGap,
    blockTop,
    blockBottom: y - lineGap,
    canvasHeight: video.height,
    highlightPhrase: String(clip.titleHighlightPhrase || ""),
    targetWidth: Math.round(targetWidth),
    targetRatio: ratio,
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
    throw new Error(`切片 ${clip.index} 至少一行标题未达到80%宽度`);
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
  return Number(
    clip.subtitles?.titleSafeBottom
      || Math.round(Number(titleLayout.canvasHeight || 1920) * 0.38)
  );
}

function buildFilterGraph(editPlan, clip, video, assPath, teacherSticker = null) {
  const filters = [];
  const concatInputs = [];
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

  editPlan.timeline.forEach((segment, index) => {
    const videoLabel = `v${index}`;
    const audioLabel = `a${index}`;
    if (segment.kind === "transition") {
      const duration = (segment.durationMs / 1000).toFixed(3);
      filters.push(
        `color=c=black:s=${video.width}x${video.height}:r=${video.fps.toFixed(3)}:d=${duration},format=yuv420p,setsar=1[${videoLabel}]`,
      );
      filters.push(
        `anullsrc=r=${video.sampleRate}:cl=${video.channelLayout},atrim=duration=${duration},aformat=sample_fmts=fltp:sample_rates=${video.sampleRate}:channel_layouts=${video.channelLayout}[${audioLabel}]`,
      );
    } else {
      const start = sourceSeconds(segment.sourceStartMs, clip.startMs);
      const end = sourceSeconds(segment.sourceEndMs, clip.startMs);
      const duration = segment.durationMs / 1000;
      // 注意：不能在单段上加 fps 滤镜——源是 VFR 时，CFR 化的段塞进 concat
      // 会把输出时长放大（实测 149s 计划 → 730s 成片）；统一放到 concat 之后转 CFR。
      const videoEffects = [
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
      filters.push(`[0:v]${videoEffects.join(",")}[${videoLabel}]`);
      filters.push(`[0:a]${audioEffects.join(",")}[${audioLabel}]`);
    }
    concatInputs.push(`[${videoLabel}][${audioLabel}]`);
  });

  filters.push(`${concatInputs.join("")}concat=n=${editPlan.timeline.length}:v=1:a=1[vcat][aout]`);
  // concat 之后：scale 到 1080p 降低内存占用（4K 源每帧 12MB，1080p 仅 3MB），再转 CFR
  const isPortrait = video.height > video.width;
  const scaleFilter = isPortrait ? "scale=1080:1920" : "scale=1920:1080";
  filters.push(`[vcat]${scaleFilter},fps=${video.fps.toFixed(3)}[vscaled]`);
  let videoLabel = "vscaled";
  if (teacherSticker) {
    const stickerDuration = Math.ceil(editPlan.outputDurationMs / 1000) + 1;
    filters.push(
      `[1:v]scale=${teacherSticker.width}:${teacherSticker.height},format=rgba,`
      + `tpad=stop_mode=clone:stop_duration=${stickerDuration},`
      + `fps=${video.fps.toFixed(3)}[teachersticker]`,
    );
    filters.push(
      `[${videoLabel}][teachersticker]overlay=x=${teacherSticker.x}:y=${teacherSticker.y}:eof_action=pass:shortest=1[vsticker]`,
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

async function render(videoPath, outputPath, clip, editPlan, video, assPath,
                      teacherSticker = null, inputSeekSeconds = clip.start) {
  const filterGraph = buildFilterGraph(
    editPlan, clip, video, assPath, teacherSticker);
  // 长片段渲染很慢（HEVC 4K 源实测约 12x 实时，305s 成片需 ~60min）：
  // 固定 30 分钟硬超时会杀掉仍在编码的 ffmpeg，留下 moov 缺失的残文件。
  // 按成片总时长动态估算：下限 30 分钟，超出部分 20x 实时 + 10 分钟余量。
  const clipSeconds =
    editPlan.timeline.reduce((sum, seg) => sum + (seg.durationMs || 0), 0) / 1000;
  const renderTimeoutMs = Math.max(30 * 60 * 1000, Math.round(clipSeconds * 20 + 600) * 1000);
  try {
  const inputArgs = [
    "-ss", String(inputSeekSeconds),
    "-i", videoPath,
  ];
  if (teacherSticker) {
    // PNG 只需解码一帧；overlay 会复用最后一帧直到主视频结束。
    // 使用 -loop 1 会在主视频为晚段高光预解码时不断灌入 PNG 帧，最终让
    // framesync 的次输入队列无限堆积（out_0_1 buffers queued）。
    inputArgs.push("-i", teacherSticker.resolvedPath);
  }
  await execFileAsync(process.env.FFMPEG_BIN || "ffmpeg", [
    "-y", "-loglevel", "warning",
    ...inputArgs,
    "-filter_complex", filterGraph,
    "-map", "[vout]",
    "-map", "[aout]",
    "-c:v", "libx264",
    "-profile:v", "high",
    "-b:v", "2800k",
    "-pix_fmt", "yuv420p",
    "-c:a", "aac",
    "-b:a", "128k",
    "-movflags", "+faststart",
    outputPath,
  ], { timeout: renderTimeoutMs, maxBuffer: MAX_BUFFER });
  } catch (err) {
    console.error(`[渲染失败] ${clip.title}: ${err.message}`);
    throw err;
  }
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  const videoPath = resolve(options.video);
  // 默认输出到 out/<videoName>/（去掉 -v2/-v3 等版本后缀）
  const videoName = basename(videoPath, extname(videoPath)).replace(/-v\d+$/, "");
  const defaultOutput = join(process.cwd(), "out", videoName);
  const outputDir = resolve(options.output || defaultOutput);
  const subtitleDir = join(outputDir, "subtitles");
  const payload = JSON.parse(await readFile(resolve(options.transcript), "utf-8"));
  const plan = validateSemanticPlan(JSON.parse(await readFile(resolve(options.plan), "utf-8")));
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
    if (clip.strictHumanBoundaries) {
      return [{
        ...clip,
        semanticStart: clip.start,
        semanticEnd: clip.end,
        startMs: Math.round(clip.start * 1000),
        endMs: Math.round(clip.end * 1000),
        duration: Math.round((clip.end - clip.start) * 1000) / 1000,
        boundaryPadding: { beforeMs: 0, afterMs: 0 },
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
      transitionDurationMs: Number(clip.transition?.durationMs ?? 0),
    });
    validateEditTimeline(editPlan);

    const hasApprovedSubtitles = Array.isArray(clip.approvedSubtitles);
    const mappedWords = hasApprovedSubtitles
      ? mapApprovedSubtitlesToOutput(
        clip.approvedSubtitles, utterances, editPlan.timeline, clip.subtitleCorrections || [],
      )
      : mapWordsToOutput(utterances, editPlan.timeline, clip.subtitleCorrections || []);
    const subtitleIntegrityAudit = hasApprovedSubtitles
      ? validateApprovedSubtitleCompleteness(clip.approvedSubtitles, mappedWords)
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
    const indexLabel = String(clip.index).padStart(2, "0");
    const measureDir = join(tmpdir(), "newcut-ass");
    await mkdir(measureDir, { recursive: true });
    const titleLayout = await resolveMeasuredTitleLayout(
      clip, clipVideo, measureDir, indexLabel);
    const layoutAudit = validateLayoutAudit(clip, captions, titleLayout);
    const ass = captionsToAss(captions, clipVideo, {
      ...(clip.subtitles || {}),
      // 字幕固定字号 85px（1080短边基准），每个时间轴事件固定单行
      fontSize: clip.subtitles?.fontSize || 85,
      title: titleDisabled(clip.title) ? "" : (clip.title || clip.coreViewpoint),
      titleLines: clip.titleLines,
      titleLineLayouts: titleLayout?.lines,
      titleHighlightPhrase: clip.titleHighlightPhrase,
      durationMs: editPlan.outputDurationMs,
      keywords: clip.keywords || [],
      highlightColor: clip.subtitles?.highlightColor,
    });
    // 字幕文件用纯 ASCII 索引名（libass 安全要求）；视频文件用「序号_高光点」中文名。
    // libass 的 fopen 在 Windows 走窄字符 API，打不开含非 ASCII 字符的路径；
    // 输出目录含中文时，把 .ass 落到系统临时目录的 ASCII 路径再烧录。
    let assPath = join(subtitleDir, `${indexLabel}.ass`);
    if (/[^\x00-\x7f]/.test(assPath)) {
      assPath = join(tmpdir(), "newcut-ass", `${indexLabel}.ass`);
      await mkdir(join(tmpdir(), "newcut-ass"), { recursive: true });
    }
    // 优先用飞书标题作为文件名（完全匹配表格）
    const outputName = `${indexLabel}_${displayName(clip.feishuTitle || clip.title)}`;
    const videoFile = join(outputDir, `${outputName}.mp4`);
    await writeFile(assPath, ass, "utf-8");
    const teacherSticker = await resolveTeacherSticker(clip, clipVideo);
    await render(
      clipMedia.path, videoFile, clip, editPlan, clipVideo,
      captions.length ? assPath : null, teacherSticker, clipMedia.inputSeekSeconds);

    resolvedPlans.push({
      ...clip,
      hook: hookRange,
      hookAudit: hookResolution.audit,
      cleanup,
      editPlan,
      captions,
      titleLayout,
      layoutAudit,
      subtitleIntegrityAudit,
      sourceFrameRateAudit: clipVideo.frameRateAudit,
      sourceMediaAudit: clipMedia.audit,
      teacherSticker: teacherSticker
        ? { ...teacherSticker, resolvedPath: undefined }
        : null,
      subtitleFile: assPath,
      videoFile,
    });
  }

  await writeFile(join(outputDir, "edit-plans.json"), JSON.stringify(resolvedPlans, null, 2), "utf-8");
  await writeFile(join(outputDir, "resolved-clips.json"), JSON.stringify(clips, null, 2), "utf-8");
  console.log(`完成：${outputDir}`);
}

if (resolve(process.argv[1] || "") === fileURLToPath(import.meta.url)) {
  main().catch(error => {
    console.error(error.message || error);
    process.exit(1);
  });
}
