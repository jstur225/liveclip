function attachPunctuation(utterance) {
  const text = String(utterance.text || "");
  const tokens = utterance.words.map(word => ({ ...word, displayText: word.text }));
  let cursor = 0;
  for (let index = 0; index < tokens.length; index += 1) {
    const token = tokens[index];
    const needle = token.text.trim();
    const found = needle ? text.indexOf(needle, cursor) : -1;
    if (found < 0) continue;
    const between = text.slice(cursor, found);
    if (index > 0) tokens[index - 1].displayText += between;
    else token.displayText = between + token.displayText;
    cursor = found + needle.length;
  }
  if (tokens.length && cursor < text.length) tokens.at(-1).displayText += text.slice(cursor);
  return tokens;
}

function applySubtitleCorrections(tokens, corrections, utteranceIndex) {
  const scoped = corrections
    .filter(item => Number(item.utteranceIndex) === utteranceIndex)
    .sort((a, b) => Number(b.startWordIndex) - Number(a.startWordIndex));
  for (const correction of scoped) {
    const start = Number(correction.startWordIndex);
    const end = Number(correction.endWordIndex ?? start);
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end < start || end >= tokens.length) {
      throw new Error(`字幕修正引用了无效字词范围：U${utteranceIndex} W${start}-W${end}`);
    }
    const trailingPunctuation = String(tokens[end].displayText || "").match(/[，。！？、；：,.!?\s]+$/u)?.[0] || "";
    tokens.splice(start, end - start + 1, {
      ...tokens[start],
      endMs: tokens[end].endMs,
      text: String(correction.replacement || ""),
      displayText: `${String(correction.replacement || "").trim()}${trailingPunctuation}`,
      correctionReason: correction.reason || "修正 ASR 错别字",
    });
  }
  return tokens;
}

function sourceTokens(utterances, corrections = []) {
  return utterances.flatMap(utterance => (
    applySubtitleCorrections(attachPunctuation(utterance), corrections, utterance.rawIndex)
  ));
}

export function mapWordsToOutput(utterances, timeline, corrections = []) {
  const words = sourceTokens(utterances, corrections);
  const mapped = [];
  for (let segmentIndex = 0; segmentIndex < timeline.length; segmentIndex += 1) {
    const segment = timeline[segmentIndex];
    if (segment.kind === "transition") continue;
    for (const word of words) {
      const midpoint = (word.startMs + word.endMs) / 2;
      if (midpoint < segment.sourceStartMs || midpoint >= segment.sourceEndMs) continue;
      const sourceStartMs = Math.max(word.startMs, segment.sourceStartMs);
      const sourceEndMs = Math.min(word.endMs, segment.sourceEndMs);
      mapped.push({
        ...word,
        part: segment.kind,
        segmentIndex,
        segmentOutputStartMs: segment.outputStartMs,
        segmentOutputEndMs: segment.outputEndMs,
        outputStartMs: segment.outputStartMs + sourceStartMs - segment.sourceStartMs,
        outputEndMs: segment.outputStartMs + sourceEndMs - segment.sourceStartMs,
      });
    }
  }
  return mapped.sort((a, b) => a.outputStartMs - b.outputStartMs);
}

export function intersectSourceSpansWithTimeline(sourceSpans, timeline) {
  const kept = (timeline || [])
    .filter(segment => segment.kind !== "transition")
    .map(segment => ({
      startMs: Number(segment.sourceStartMs),
      endMs: Number(segment.sourceEndMs),
    }))
    .filter(span => span.endMs > span.startMs)
    .sort((left, right) => left.startMs - right.startMs || left.endMs - right.endMs)
    .reduce((merged, span) => {
      const previous = merged.at(-1);
      if (previous && span.startMs <= previous.endMs) {
        previous.endMs = Math.max(previous.endMs, span.endMs);
      } else merged.push({ ...span });
      return merged;
    }, []);
  return (sourceSpans || [])
    .flatMap(source => kept.map(span => ({
      startMs: Math.max(Number(source.startMs), span.startMs),
      endMs: Math.min(Number(source.endMs), span.endMs),
    })))
    .filter(span => span.endMs > span.startMs)
    .sort((left, right) => left.startMs - right.startMs || left.endMs - right.endMs);
}

export function distributeTextAcrossSourceSpans(text, sourceSpans) {
  const clean = String(text || "").trim();
  const characters = [...clean];
  if (!characters.length) return [];
  let cursor = 0;
  const spans = (sourceSpans || [])
    .map(span => ({ startMs: Number(span.startMs), endMs: Number(span.endMs) }))
    .filter(span => span.endMs > span.startMs)
    .map(span => {
      const durationMs = span.endMs - span.startMs;
      const resolved = {
        ...span,
        virtualStartMs: cursor,
        virtualEndMs: cursor + durationMs,
      };
      cursor += durationMs;
      return resolved;
    });
  if (!spans.length) throw new Error("批准字幕没有可用的保留音视频区间");
  const tokenWidth = cursor / characters.length;
  // 人工稿里的拼音和英文短词必须作为一个显示单元。逐字分配会让
  // cheng 的 chen/g 落入删除口误前后的两个媒体片段，无法同屏显示。
  const tokens = clean.match(/[A-Za-z]+|[\s\S]/gu) || [];
  let characterIndex = 0;
  return tokens.map(token => {
    const virtualStartMs = characterIndex * tokenWidth;
    characterIndex += [...token].length;
    const virtualEndMs = characterIndex * tokenWidth;
    const virtualMidpoint = (virtualStartMs + virtualEndMs) / 2;
    const span = spans.find(item => virtualMidpoint < item.virtualEndMs) || spans.at(-1);
    const clippedStart = Math.max(virtualStartMs, span.virtualStartMs);
    const clippedEnd = Math.min(virtualEndMs, span.virtualEndMs);
    return {
      text: token,
      startMs: span.startMs + clippedStart - span.virtualStartMs,
      endMs: span.startMs + clippedEnd - span.virtualStartMs,
    };
  });
}

function normalizedApprovedText(text) {
  return String(text || "").replace(/[\p{P}\p{S}\s]+/gu, "");
}

export function mapApprovedSubtitlesToOutput(
  approvedSubtitles,
  utterances,
  timeline,
  corrections = [],
) {
  const approvedIndexes = new Set(approvedSubtitles.map(entry => Number(entry.utteranceIndex)));
  const remappedIndexes = new Set();
  const prepared = approvedSubtitles.map(entry => {
    const utteranceIndex = Number(entry.utteranceIndex);
    const rawSpans = Array.isArray(entry.sourceSpans) && entry.sourceSpans.length
      ? entry.sourceSpans
      : [{ startMs: Number(entry.sourceStartMs), endMs: Number(entry.sourceEndMs) }];
    const keptSpans = intersectSourceSpansWithTimeline(rawSpans, timeline);
    if (!keptSpans.length) throw new Error(`批准字幕 U${utteranceIndex} 没有可用音视频区间`);
    const sourceDurationMs = rawSpans.reduce(
      (sum, span) => sum + Math.max(0, Number(span.endMs) - Number(span.startMs)), 0,
    );
    const keptDurationMs = keptSpans.reduce(
      (sum, span) => sum + Math.max(0, Number(span.endMs) - Number(span.startMs)), 0,
    );
    const edited = String(entry.text || "").trim()
      !== String(utterances[utteranceIndex]?.text || "").trim();
    // When a VAD/media cut crosses an otherwise unchanged utterance, the old
    // word-midpoint mapping silently drops characters whose estimated ASR time
    // fell inside the removed pause. Rebuild that one utterance across its kept
    // spans so the exact human-approved text survives.
    if (edited || keptDurationMs < sourceDurationMs) remappedIndexes.add(utteranceIndex);
    return { entry, utteranceIndex, keptSpans };
  });

  const unchangedTokens = mapWordsToOutput(utterances, timeline, corrections)
    .filter(token => approvedIndexes.has(Number(token.utteranceIndex))
      && !remappedIndexes.has(Number(token.utteranceIndex)));
  const rebuiltSourceTokens = prepared
    .filter(item => remappedIndexes.has(item.utteranceIndex))
    .flatMap(item => distributeTextAcrossSourceSpans(item.entry.text, item.keptSpans)
      .map((token, index) => ({
        utteranceIndex: item.utteranceIndex,
        wordIndex: index,
        startMs: token.startMs,
        endMs: token.endMs,
        text: token.text,
        displayText: token.text,
        approved: true,
        remappedAfterMediaCut: true,
      })));
  const mapped = [...unchangedTokens];
  timeline.forEach((segment, segmentIndex) => {
    if (segment.kind === "transition") return;
    for (const token of rebuiltSourceTokens) {
      const midpoint = (token.startMs + token.endMs) / 2;
      if (midpoint < segment.sourceStartMs || midpoint >= segment.sourceEndMs) continue;
      const sourceStartMs = Math.max(token.startMs, segment.sourceStartMs);
      const sourceEndMs = Math.min(token.endMs, segment.sourceEndMs);
      mapped.push({
        ...token,
        part: segment.kind,
        segmentIndex,
        segmentOutputStartMs: segment.outputStartMs,
        segmentOutputEndMs: segment.outputEndMs,
        outputStartMs: segment.outputStartMs + sourceStartMs - segment.sourceStartMs,
        outputEndMs: segment.outputStartMs + sourceEndMs - segment.sourceStartMs,
      });
    }
  });
  return mapped.sort((left, right) => left.outputStartMs - right.outputStartMs);
}

export function validateApprovedSubtitleCompleteness(approvedSubtitles, mappedWords) {
  const rows = [];
  for (const entry of approvedSubtitles) {
    const utteranceIndex = Number(entry.utteranceIndex);
    const expected = normalizedApprovedText(entry.text);
    const bodyTokens = mappedWords
      .filter(token => token.part === "body" && Number(token.utteranceIndex) === utteranceIndex)
      .sort((left, right) => left.outputStartMs - right.outputStartMs);
    const actual = normalizedApprovedText(
      bodyTokens.map(token => token.displayText ?? token.text ?? "").join(""),
    );
    if (actual !== expected) {
      throw new Error(
        `批准字幕 U${utteranceIndex} 在媒体剪辑后丢字：expected=${expected} actual=${actual}`,
      );
    }
    rows.push({ utteranceIndex, expectedChars: [...expected].length, status: "passed" });
  }
  return { status: "passed", checkedUtterances: rows.length, rows };
}

function visibleLength(text) {
  return String(text || "").replace(/\s+/g, "").length;
}

function cleanCaptionEdges(text) {
  return String(text || "")
    .trim()
    .replace(/^[，。！？、；：,.!?\s]+/u, "")
    .replace(/[，。！？、；：,.!?\s]+$/u, "")
    .trim();
}

function finalizeCaptionText(text, preservePunctuation = false) {
  if (!preservePunctuation) return cleanCaptionEdges(text);
  // 人工批准终稿只清理行尾空白；内部可见空格和所有标点逐字保留。
  return String(text || "").replace(/\s+$/u, "");
}

function cleanTitleText(text) {
  // 飞书原题仍由上游逐字校验；画面标题把行首/行尾标点作为分行边界，
  // 并去掉字段中用于分隔标题前后半句的冒号。
  return cleanCaptionEdges(text).replace(/[：:]/gu, "");
}

function wrapTitle(text, maxChars = 9) {
  const clean = cleanTitleText(text);
  if (visibleLength(clean) <= maxChars) return clean;
  const midpoint = clean.length / 2;
  const boundaries = [...new Intl.Segmenter("zh-CN", { granularity: "word" }).segment(clean)]
    .map(segment => segment.index + segment.segment.length)
    .filter(index => index > 0 && index < clean.length)
    .sort((a, b) => Math.abs(a - midpoint) - Math.abs(b - midpoint));
  const split = boundaries[0] || Math.ceil(clean.length / 2);
  return `${clean.slice(0, split)}\\N${clean.slice(split)}`;
}

function resolveTitleLines(text, maxChars, titleLines = null) {
  const explicitLines = Array.isArray(titleLines)
    ? titleLines.map(cleanTitleText).filter(Boolean)
    : [];
  if (explicitLines.length > 2) throw new Error("观点标题最多允许两行");
  // 飞书只提供一行长标题时仍需自动拆成两行，不能因为 titleLines=[title]
  // 就绕过标题自适应。
  if (explicitLines.length === 1 && visibleLength(explicitLines[0]) > maxChars) {
    return wrapTitle(explicitLines[0], maxChars).split("\\N");
  }
  return explicitLines.length ? explicitLines : wrapTitle(text, maxChars).split("\\N");
}

function titleLineToAss(text, highlightPhrase, color = "0038E8FF") {
  const raw = String(text || "");
  const phrase = String(highlightPhrase || "");
  const at = phrase ? raw.indexOf(phrase) : -1;
  if (at < 0) return escapeAss(raw);
  const prefix = escapeAss(raw.slice(0, at));
  const highlighted = escapeAss(phrase);
  const suffix = escapeAss(raw.slice(at + phrase.length));
  return prefix + "{\\c&H" + color + "&}" + highlighted
    + "{\\c&H00FFFFFF&}" + suffix;
}

function splitLongCaptionToken(word, maxChars) {
  const display = String(word.displayText || word.text || "");
  if (visibleLength(display) <= maxChars) return [word];
  const characters = [...display];
  const parts = [];
  for (let index = 0; index < characters.length; index += maxChars) {
    parts.push(characters.slice(index, index + maxChars).join(""));
  }
  const durationMs = Math.max(1, word.outputEndMs - word.outputStartMs);
  return parts.map((part, index) => ({
    ...word,
    text: part,
    displayText: part,
    outputStartMs: Math.round(word.outputStartMs + durationMs * index / parts.length),
    outputEndMs: Math.round(word.outputStartMs + durationMs * (index + 1) / parts.length),
  }));
}

function captionToAss(
  text, maxCharsPerLine = 13, maxLines = 1, preservePunctuation = false,
) {
  const clean = finalizeCaptionText(text, preservePunctuation);
  if (visibleLength(clean) <= maxCharsPerLine) return escapeAss(clean);
  if (visibleLength(clean) > maxCharsPerLine * maxLines) {
    throw new Error(`字幕超过${maxLines}行容量，必须先拆成多个时间轴事件：${clean}`);
  }
  const characters = [...clean];
  const minimumSplit = Math.max(1, characters.length - maxCharsPerLine);
  const maximumSplit = Math.min(maxCharsPerLine, characters.length - 1);
  const midpoint = characters.length / 2;
  const wordBoundaries = new Set(
    [...new Intl.Segmenter("zh-CN", { granularity: "word" }).segment(clean)]
      .map(segment => [...clean.slice(0, segment.index + segment.segment.length)].length),
  );
  const candidates = [];
  for (let split = minimumSplit; split <= maximumSplit; split += 1) {
    const left = characters.slice(0, split).join("");
    let score = -Math.abs(split - midpoint) * 2;
    if (/[，。！？、；：,.!?;:]$/u.test(left)) score += 80;
    if (wordBoundaries.has(split)) score += 30;
    candidates.push({ split, score });
  }
  candidates.sort((a, b) => b.score - a.score || Math.abs(a.split - midpoint) - Math.abs(b.split - midpoint));
  const split = candidates[0]?.split || Math.ceil(characters.length / 2);
  return `${escapeAss(characters.slice(0, split).join(""))}\\N${escapeAss(characters.slice(split).join(""))}`;
}

const SHORT_INTERJECTION_RE = /^(?:嗯+|啊+|哎+|唉+|呃+|哦+|诶+|欸+|呀+|哈+|哼+)[，。！？、；：,.!?;:\s]*$/u;

function isShortInterjection(text) {
  return SHORT_INTERJECTION_RE.test(String(text || "").trim());
}

function boundaryScore(words, endIndex, maxChars) {
  const chunk = words.slice(0, endIndex);
  const text = chunk.map(word => word.displayText).join("").trim();
  const fullText = words.map(word => word.displayText).join("").trim();
  const next = words[endIndex];
  const length = visibleLength(text);
  const gapMs = next ? next.outputStartMs - chunk.at(-1).outputEndMs : 0;
  let score = 40 - Math.abs(maxChars - length) * 2;

  if (next) {
    const wordBoundaries = new Set(
      [...new Intl.Segmenter("zh-CN", { granularity: "word" }).segment(fullText)]
        .map(segment => segment.index + segment.segment.length),
    );
    if (!wordBoundaries.has(text.length)) score -= 180;
  }

  if (/[。！？.!?]\s*$/.test(text)) score += 120;
  else if (/[，、；：,;:]\s*$/.test(text)) score += 85;
  if (gapMs >= 420) score += 80;
  else if (gapMs >= 220) score += 45;
  else if (gapMs >= 120) score += 18;

  const cleanEnd = cleanCaptionEdges(text);
  const nextText = String(next?.displayText || "").trim();
  const cleanNext = cleanCaptionEdges(nextText);
  if (next && cleanEnd.at(-1) === cleanCaptionEdges(nextText).at(0)) score -= 180;
  if (next && /(因为|所以|但是|不过|然后|如果|而且|以及|比如|就是|其实|另外|同时)$/.test(cleanEnd)) score -= 140;
  if (next && /^(的|了|呢|吧|吗|啊|呀|着|过|得|地|嘛|呗)/.test(nextText)) score -= 140;
  if (next && /^(因为|所以|但是|不过|然后|如果|而且|比如|就是|其实|另外|同时)/.test(nextText)) score += 35;
  if (length < Math.min(6, maxChars)) score -= 45;
  // “嗯，”“哎，”不是独立语义字幕。只要后面还有正文，就禁止在这里切开；
  // 音频仍完整保留，字幕与后续表达一起分组。
  if (next && endIndex === 1 && isShortInterjection(text)) score -= 500;
  // 不在标点前留下“块，”“的。”这类单字孤儿字幕。宁可让上一条稍短，
  // 下一条从完整词尾开始，避免100~200ms的单字闪屏。
  if (
    next
    && visibleLength(cleanNext) === 1
    && /[，。！？、；：,.!?;:]\s*$/u.test(nextText)
  ) score -= 400;
  return score;
}

function takeSemanticChunk(words, options) {
  const candidates = [];
  let chars = 0;
  for (let index = 0; index < words.length; index += 1) {
    const nextChars = visibleLength(words[index].displayText);
    if (index > 0 && chars + nextChars > options.maxChars) break;
    chars += nextChars;
    const durationMs = words[index].outputEndMs - words[0].outputStartMs;
    candidates.push({
      endIndex: index + 1,
      score: boundaryScore(words, index + 1, options.maxChars)
        - Math.max(0, durationMs - options.maxDurationMs) / 20,
    });
  }
  if (!candidates.length) return words.splice(0, 1);
  candidates.sort((a, b) => b.score - a.score || b.endIndex - a.endIndex);
  return words.splice(0, candidates[0].endIndex);
}

function mergeStandaloneInterjectionGroups(groups) {
  const merged = [];
  for (let index = 0; index < groups.length; index += 1) {
    const group = groups[index];
    const next = groups[index + 1];
    const text = group.words.map(word => word.displayText).join("");
    if (
      next
      && group.part === next.part
      && group.segmentIndex === next.segmentIndex
      && isShortInterjection(text)
    ) {
      next.words = [...group.words, ...next.words];
      continue;
    }
    merged.push(group);
  }
  return merged;
}

export function groupCaptions(words, config = {}) {
  const maxCharsPerLine = Number(config.maxCharsPerLine || 13);
  const maxLines = Number(config.maxLines || 1);
  const options = {
    maxChars: maxCharsPerLine * maxLines,
    maxDurationMs: 3400,
    minDisplayMs: 700,
    ...config,
  };
  // 最终保险：即便 ASR 返回一个超长 token，也先拆到单个字幕事件的容量内，
  // 避免固定字号字幕在 WrapStyle=2 下横向溢出。
  const normalizedWords = words.flatMap(word => splitLongCaptionToken(word, options.maxChars));
  const captions = [];
  const groups = [];
  for (const word of normalizedWords) {
    const key = `${word.part}:${word.segmentIndex}:${word.utteranceIndex}`;
    const current = groups.at(-1);
    if (!current || current.key !== key) {
      groups.push({
        key,
        part: word.part,
        segmentIndex: word.segmentIndex,
        words: [word],
      });
    }
    else current.words.push(word);
  }

  for (const group of mergeStandaloneInterjectionGroups(groups)) {
    let remainingWords = [...group.words];
    while (remainingWords.length) {
      const chunk = takeSemanticChunk(remainingWords, options);
      const segmentStartMs = Number(chunk[0].segmentOutputStartMs ?? 0);
      const segmentEndMs = Number(
        chunk.at(-1).segmentOutputEndMs ?? Number.POSITIVE_INFINITY);
      captions.push({
        // 字幕事件不能越过所属媒体片段。尤其 hook/body 交界处，禁止
        // 通过显示补边把上一段字幕带到下一段画面。
        startMs: Math.max(0, segmentStartMs, chunk[0].outputStartMs - 60),
        endMs: Math.min(
          segmentEndMs,
          Math.max(
            chunk.at(-1).outputEndMs + 120,
            chunk[0].outputStartMs + options.minDisplayMs,
          ),
        ),
        text: finalizeCaptionText(
          chunk.map(word => word.displayText).join(""),
          Boolean(options.preserveCaptionPunctuation),
        ),
        part: chunk[0].part,
      });
    }
  }

  for (let index = 0; index < captions.length - 1; index += 1) {
    captions[index].endMs = Math.min(captions[index].endMs, captions[index + 1].startMs - 40);
    // 非重叠是硬约束。旧版在裁剪后再次强制300ms最短显示，
    // 会把短语气词重新延长到下一条字幕之上，触发libass上下堆叠。
  }
  return captions.filter(caption => caption.text && caption.endMs > caption.startMs);
}

function assTime(milliseconds) {
  const totalCentiseconds = Math.max(0, Math.round(milliseconds / 10));
  const hours = Math.floor(totalCentiseconds / 360000);
  const minutes = Math.floor((totalCentiseconds % 360000) / 6000);
  const seconds = Math.floor((totalCentiseconds % 6000) / 100);
  const centiseconds = totalCentiseconds % 100;
  return `${hours}:${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}.${String(centiseconds).padStart(2, "0")}`;
}

function escapeAss(text) {
  return String(text || "")
    .replace(/[{}]/g, "")
    .replace(/\r?\n/g, "\\N");
}

// 重点词高亮：输入须已 escapeAss（剥掉 {} 天然防注入）；关键词同样先 escapeAss 再匹配。
// 单遍扫描取最早命中，命中段包 {\c&H<color>&}…{\c&H00FAFAFA&}（结束色 = Default 主色），
// 同位置优先更长词（按长度降序），不重叠、不二次包裹；未命中静默跳过。
function highlightKeywords(text, keywords, color = "0038E8FF") {
  if (!keywords?.length || !text) return text;
  const reset = `{\\c&H00FAFAFA&}`;
  const open = `{\\c&H${color}&}`;
  const sorted = [...keywords].sort((a, b) => b.length - a.length);
  let result = "";
  let cursor = 0;
  while (cursor < text.length) {
    let best = null;
    for (const kw of sorted) {
      const at = text.indexOf(kw, cursor);
      if (at >= 0 && (best === null || at < best.index)) best = { index: at, keyword: kw };
    }
    if (!best) {
      result += text.slice(cursor);
      break;
    }
    result += `${text.slice(cursor, best.index)}${open}${best.keyword}${reset}`;
    cursor = best.index + best.keyword.length;
  }
  return result;
}

// `canvas` is the coordinate system on which libass will draw, not the source
// media resolution.  Callers that scale before applying the ASS filter must
// pass the post-scale delivery canvas so every pixel value below (font size,
// margins and explicit title positions) keeps its documented meaning.
export function captionsToAss(captions, canvas, config = {}) {
  const fontName = config.fontName || "Hiragino Sans GB W6";
  // 字幕固定使用 85px（1080 短边基准）；只随最终交付画布的短边等比换算。
  // 竖屏 1080x1920 保持 85px，不按 1920 长边二次放大；每个字幕事件固定单行。
  const baseFontSize = config.fontSize || 85;
  const fontSize = Math.round(baseFontSize * Math.min(canvas.width, canvas.height) / 1080);
  // 字幕高度 25%：底边距 = 交付画布高 25%（1080x1920 → 480px）；显式 marginV 仍可覆盖
  const marginV = config.marginV ?? Math.round(canvas.height * 0.25);
  // 使用字体文件中的 PostScript 名称，避免 libass 按展示名匹配失败后回退到微软雅黑。
  const titleFontName = config.titleFontName || "NotoSerifCJKsc-Black";
  const baseTitleMarginV = config.titleMarginV || 105;
  const titleMarginV = Math.round(baseTitleMarginV * canvas.height / 1080);
  const titleMaxChars = config.titleMaxChars || 9;
  const titleLines = config.titleLines || null;
  const explicitTitleLineLayouts = Array.isArray(config.titleLineLayouts)
    ? config.titleLineLayouts
      .map(item => ({
        ...item,
        text: cleanTitleText(item?.text || ""),
        fontSize: Number(item?.fontSize || 0),
        x: Number(item?.x ?? canvas.width / 2),
        y: Number(item?.y || 0),
      }))
      .filter(item => item.text)
    : [];
  const title = cleanTitleText(config.title || "");
  // 标题字号自适应：正式CLI会用libass实测并校准到画布80%；这里保留纯函数估算兜底。
  // ASS Title 样式使用 ScaleX=105，计算字号时先抵消横向缩放，避免实际超过目标宽度。
  const titleScaleX = 105;
  const titleWidthRatio = Number(config.titleWidthRatio || 0.8);
  const targetWidth = canvas.width * titleWidthRatio / (titleScaleX / 100);
  const allLines = explicitTitleLineLayouts.length
    ? explicitTitleLineLayouts.map(item => item.text)
    : resolveTitleLines(title, titleMaxChars, titleLines).filter(Boolean);
  const maxLineLength = Math.max(...allLines.map(line => visibleLength(line)), 1);
  // 中文字符宽度约等于字号，所以 字号 = 目标宽度 / 最长行字符数
  const estimatedTitleFontSize = Math.min(
    Math.round(targetWidth / maxLineLength),
    Math.round(360 * Math.min(canvas.width, canvas.height) / 1080)
  );
  // 正式渲染由CLI用相同libass字体试绘后传入真实测量字号；纯函数调用保留估算兜底。
  const titleFontSize = Number(config.titleFontSize || estimatedTitleFontSize);
  const fallbackTitleLayouts = allLines.map((line, index) => ({
    text: line,
    fontSize: titleFontSize,
    x: canvas.width / 2,
    y: titleMarginV + index * Math.round(titleFontSize * 1.18),
  }));
  const renderedTitleLayouts = explicitTitleLineLayouts.length
    ? explicitTitleLineLayouts
    : fallbackTitleLayouts;
  const titleHighlightPhrase = String(config.titleHighlightPhrase || "");
  const durationMs = Number(config.durationMs || 0);
  const keywordsEscaped = (config.keywords || [])
    .map(keyword => escapeAss(keyword))
    .filter(Boolean);
  const highlightColor = config.highlightColor || "0038E8FF";
  const maxCharsPerLine = Number(config.maxCharsPerLine || 13);
  const maxLines = Number(config.maxLines || 1);
  const preserveCaptionPunctuation = Boolean(config.preserveCaptionPunctuation);
  const header = `[Script Info]
ScriptType: v4.00+
PlayResX: ${canvas.width}
PlayResY: ${canvas.height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,${fontName},${fontSize},&H00FAFAFA,&H000000FF,&H760B0E12,&H00000000,0,0,0,0,100,100,0,0,1,4,0,2,90,90,${marginV},1
Style: Title,${titleFontName},${titleFontSize},&H00FFFFFF,&H000000FF,&H00000000,&H70000000,-1,0,0,0,${titleScaleX},105,1,0,1,6,9,8,45,45,${titleMarginV},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text`;
  const events = [];
  if (title && durationMs > 0) {
    events.push(...renderedTitleLayouts.map(layout => {
      const fontOverride = layout.fontSize > 0
        ? "\\fs" + Math.round(layout.fontSize)
        : "";
      const position = "\\an8\\pos(" + Math.round(layout.x)
        + "," + Math.round(layout.y) + ")";
      const styled = titleLineToAss(
        layout.text, titleHighlightPhrase, highlightColor);
      return "Dialogue: 1,0:00:00.00," + assTime(durationMs)
        + ",Title,,0,0,0,,{" + position + fontOverride + "}" + styled;
    }));
  }
  events.push(...captions.map(caption => (
    `Dialogue: 0,${assTime(caption.startMs)},${assTime(caption.endMs)},Default,,0,0,0,,${highlightKeywords(captionToAss(caption.text, maxCharsPerLine, maxLines, preserveCaptionPunctuation), keywordsEscaped, highlightColor)}`
  )));
  return `${header}\n${events.join("\n")}\n`;
}
