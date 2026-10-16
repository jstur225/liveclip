const DEFAULTS = Object.freeze({
  // 正式流程会关闭此旧字词-gap检测，改为注入独立 FSMN-VAD 区间。
  // 默认值仍与生产阈值一致，避免手工调用恢复已废弃的 400ms 气口。
  maxPauseMs: 1000,
  keepPauseMs: 0,
  minRemovalMs: 80,
});

function mergeRanges(ranges) {
  const sorted = ranges
    .filter(range => range.endMs > range.startMs)
    .sort((a, b) => a.startMs - b.startMs);
  const merged = [];
  for (const range of sorted) {
    const previous = merged.at(-1);
    if (!previous || range.startMs > previous.endMs) {
      merged.push({ ...range, reasons: [range.reason] });
      continue;
    }
    previous.endMs = Math.max(previous.endMs, range.endMs);
    if (!previous.reasons.includes(range.reason)) previous.reasons.push(range.reason);
  }
  return merged;
}

function bridgesConfirmedNoSpeech(range) {
  return (range.reasons || []).some(reason => (
    String(reason || "").includes("无语音停顿")
    || String(reason || "").includes("低能量边界")
  ));
}

function bridgeTinyRemovalIslands(ranges, maxGapMs = 150, protectedSpans = []) {
  const bridged = [];
  for (const raw of ranges) {
    const current = { ...raw, reasons: [...(raw.reasons || [])] };
    const previous = bridged.at(-1);
    const gapMs = previous ? current.startMs - previous.endMs : Number.POSITIVE_INFINITY;
    const gapContainsVerifiedSpeech = previous && protectedSpans.some(span => (
      Math.min(current.startMs, span.endMs) > Math.max(previous.endMs, span.startMs)
    ));
    // Endpoint padding can leave a one-to-seven-frame silent flash between a
    // human deletion and an acoustically confirmed pause. Bridge only tiny
    // islands adjacent to no-speech evidence; never bridge two ordinary
    // content deletions merely because they are close.
    if (previous && gapMs >= 0 && gapMs <= maxGapMs
      && !gapContainsVerifiedSpeech
      && (bridgesConfirmedNoSpeech(previous) || bridgesConfirmedNoSpeech(current))) {
      previous.endMs = Math.max(previous.endMs, current.endMs);
      previous.reasons.push(...current.reasons.filter(reason => !previous.reasons.includes(reason)));
      previous.residualIslandCleanup = {
        bridgedGapMs: gapMs,
        thresholdMs: maxGapMs,
        requiresNoSpeechEvidence: true,
      };
    } else bridged.push(current);
  }
  return bridged;
}

export function closeManualRemovalSeams(words, ranges, maxPauseMs = 1000) {
  const merged = mergeRanges(ranges).map(range => ({
    ...range,
    reason: range.reasons.join("；"),
  }));
  if (!merged.length) return [];

  const timedWords = words
    .filter(word => Number.isFinite(Number(word.startMs))
      && Number.isFinite(Number(word.endMs))
      && Number(word.endMs) > Number(word.startMs))
    .map(word => ({
      ...word,
      startMs: Number(word.startMs),
      endMs: Number(word.endMs),
    }))
    .sort((left, right) => left.startMs - right.startMs);
  const isRemovedWord = word => {
    const midpoint = (word.startMs + word.endMs) / 2;
    return merged.some(range => midpoint >= range.startMs && midpoint < range.endMs);
  };
  const keptWords = timedWords.filter(word => !isRemovedWord(word));
  const threshold = Number(maxPauseMs);

  return merged.map(range => {
    const previous = keptWords
      .filter(word => word.endMs <= range.startMs)
      .at(-1);
    const next = keptWords.find(word => word.startMs >= range.endMs);
    if (!previous || !next) return range;

    const leftNoSpeechMs = Math.max(0, range.startMs - previous.endMs);
    const rightNoSpeechMs = Math.max(0, next.startMs - range.endMs);
    const stitchedNoSpeechMs = leftNoSpeechMs + rightNoSpeechMs;
    if (stitchedNoSpeechMs <= threshold) return range;

    return {
      ...range,
      startMs: previous.endMs,
      endMs: next.startMs,
      reason: `${range.reason}；人工删除后拼接静默 ${stitchedNoSpeechMs}ms（>${threshold}ms），边界收口`,
      seamCleanup: {
        originalStartMs: range.startMs,
        originalEndMs: range.endMs,
        leftNoSpeechMs,
        rightNoSpeechMs,
        stitchedNoSpeechMs,
        thresholdMs: threshold,
        comparison: "strictly_greater",
        keepNoSpeechMs: 0,
      },
    };
  });
}

function detectPauseRemovals(words, options) {
  const removals = [];
  for (let index = 0; index < words.length - 1; index += 1) {
    const current = words[index];
    const next = words[index + 1];
    const gap = next.startMs - current.endMs;
    if (gap <= options.maxPauseMs) continue;
    const trimEachSide = options.keepPauseMs / 2;
    const startMs = Math.round(current.endMs + trimEachSide);
    const endMs = Math.round(next.startMs - trimEachSide);
    if (endMs - startMs < options.minRemovalMs) continue;
    removals.push({
      type: "pause",
      startMs,
      endMs,
      removedMs: endMs - startMs,
      reason: options.keepPauseMs > 0
        ? `将 ${gap}ms 气口压缩为 ${options.keepPauseMs}ms`
        : `删除 ${gap}ms 字词间隔`,
    });
  }
  return removals;
}

export function buildCleanupPlan(words, range, config = {}) {
  const options = { ...DEFAULTS, ...config };
  const scopedWords = words
    .filter(word => word.endMs > range.startMs && word.startMs < range.endMs)
    .sort((a, b) => a.startMs - b.startMs);
  // 自动层只允许删除纯无声区间。任何“嗯、啊、就就、就是就是”等有声内容
  // 都必须保留，除非人工在飞书终稿中明确删除并作为 manual range 传入。
  const autoRemovals = config.autoDetect === false
    ? []
    : detectPauseRemovals(scopedWords, options);
  const manualRemovals = (config.removeSourceRangesMs || []).map(rangeItem => ({
    ...rangeItem,
    type: "manual",
    startMs: Number(rangeItem.startMs),
    endMs: Number(rangeItem.endMs),
    removedMs: Number(rangeItem.endMs) - Number(rangeItem.startMs),
    reason: rangeItem.reason || "人工确认的媒体删除区间",
  }));
  const removals = bridgeTinyRemovalIslands(
    mergeRanges([...autoRemovals, ...manualRemovals]),
    Number(config.maxResidualIslandMs ?? 150),
    (config.protectedSpeechIslands || []).map(span => ({
      startMs: Number(span.startMs),
      endMs: Number(span.endMs),
    })),
  )
    .map(item => ({
      ...item,
      startMs: Math.max(range.startMs, item.startMs),
      endMs: Math.min(range.endMs, item.endMs),
    }))
    .filter(item => item.endMs - item.startMs >= options.minRemovalMs);
  return {
    config: options,
    wordsInspected: scopedWords.length,
    removals,
    totalRemovedMs: removals.reduce((sum, item) => sum + item.endMs - item.startMs, 0),
  };
}

export function subtractRemovalRanges(range, removals, minSpanMs = 40) {
  let cursor = range.startMs;
  const spans = [];
  for (const removal of removals) {
    if (removal.endMs <= cursor || removal.startMs >= range.endMs) continue;
    const keepEnd = Math.max(cursor, Math.min(range.endMs, removal.startMs));
    if (keepEnd - cursor >= minSpanMs) spans.push({ sourceStartMs: cursor, sourceEndMs: keepEnd });
    cursor = Math.max(cursor, removal.endMs);
    if (cursor >= range.endMs) break;
  }
  if (range.endMs - cursor >= minSpanMs) {
    spans.push({ sourceStartMs: cursor, sourceEndMs: range.endMs });
  }
  return spans;
}
