// Frame selection adapted from dbs-video-pause (MIT, see dbs-video-pause.LICENSE).
import { execFile } from "node:child_process";
import { promisify } from "node:util";

const run = promisify(execFile);
const align = "aresample=48000:async=1:min_hard_comp=0.025:first_pts=0";
const roundEven = x => x - Math.floor(x) === 0.5 ? 2 * Math.round(x / 2) : Math.round(x);

async function detect(file, db) {
  const { stderr } = await run(process.env.FFMPEG_BIN || "ffmpeg", [
    "-nostdin", "-nostats", "-hide_banner", "-i", file, "-map", "0:a:0",
    "-af", align + ",silencedetect=n=" + db + "dB:d=0.08", "-f", "null", "-",
  ], { maxBuffer: 16 * 1024 * 1024, timeout: 300000 });
  const starts = [...stderr.matchAll(/silence_start: ([0-9.]+)/g)];
  const ends = [...stderr.matchAll(/silence_end: ([0-9.]+)/g)];
  if (starts.length !== ends.length) throw new Error("DBS 静音边界不完整");
  return starts.map((m, i) => [Number(m[1]), Number(ends[i][1])]);
}

export function planCompact(gaps, quiet, rate, durationMs) {
  const fps = rate > 35 ? 60 : 30;
  const frames = Math.floor(durationMs * fps / 1000);
  const merged = [];
  for (const [start, end] of gaps) {
    const prev = merged.at(-1);
    if (prev && start - prev[1] < 0.06 && quiet.some(([x,y]) => x <= prev[1] && y >= start)) {
      prev[1] = end;
    } else merged.push([start, end]);
  }
  const cuts = [];
  for (const [a, b] of merged) {
    if (b - a < 0.12 - 1e-6) continue;
    const lo = Math.ceil(a * fps), hi = Math.min(frames, Math.floor(b * fps));
    const count = Math.min(hi - lo, roundEven((b - a - 0.04) * fps));
    if (count <= 0) continue;
    const first = Math.max(lo, Math.min(hi - count, roundEven((a + b) * fps / 2 - count / 2)));
    cuts.push([first, first + count]);
  }
  const removed = cuts.reduce((n, [a,b]) => n + b - a, 0);
  const left = frames - removed;
  if (removed && (left < fps || left < frames / 2)) throw new Error("DBS 预检保留不足一秒或一半，已停止");
  return { fps, frames, cuts, removedFrames: removed, outputFrames: left,
    sourceDurationMs: durationMs, outputDurationMs: removed ? Math.round(left * 1000 / fps) : durationMs };
}

export async function analyzeCompact(audio, rate, durationMs) {
  return planCompact(await detect(audio, -35), await detect(audio, -30), rate, durationMs);
}

// A single frame mask is applied to both streams before drawing the retimed ASS.
export function compactFilters({ fps, frames, cuts }) {
  const mask = cuts.map(([a,b]) => "between(n," + a + "," + (b-1) + ")").join("+");
  const select = "select='not(" + mask + ")'";
  const samples = 48000 / fps;
  return {
    video: "fps=" + fps + ":start_time=0,tpad=stop_mode=clone:stop=3,trim=end_frame=" +
      frames + "," + select + ",setpts=N/(" + fps + "*TB)",
    audio: align + ",apad,atrim=end_sample=" + frames * samples +
      ",asetnsamples=n=" + samples + ",a" + select + ",asetpts=N/SR/TB",
  };
}

export function compactTimeline(plan, captions, audit) {
  if (!audit.cuts.length) return { plan, captions };
  const ms = n => n * 1000 / audit.fps;
  const gaps = audit.cuts.map(([a,b]) => [ms(a), ms(b)]);
  const end = ms(audit.frames);
  const map = t => Math.round(Math.min(t, end) - gaps.reduce(
    (n,[a,b]) => n + Math.max(0, Math.min(t,b) - a), 0));
  const timeline = [];
  for (const row of plan.timeline) {
    const append = (a,b) => {
      const start = map(a), stop = map(b);
      if (stop <= start) return;
      const part = { ...row, outputStartMs: start, outputEndMs: stop, durationMs: stop - start };
      if (row.kind !== "transition") {
        part.sourceStartMs = row.sourceStartMs + Math.round(a) - row.outputStartMs;
        part.sourceEndMs = row.sourceStartMs + Math.round(b) - row.outputStartMs;
      }
      timeline.push(part);
    };
    let cursor = row.outputStartMs;
    const stop = Math.min(row.outputEndMs, end);
    for (const [a,b] of gaps) {
      if (a >= stop) break;
      if (b <= cursor) continue;
      if (cursor < a) append(cursor,a);
      cursor = b;
    }
    if (cursor < stop) append(cursor,stop);
  }
  const mapped = captions.map(c => ({...c, startMs: map(c.startMs), endMs: map(c.endMs)}));
  // ASR can place a single character entirely inside silence. Preserve its
  // text in the closest surviving caption without crossing the hook boundary.
  for (let i = mapped.length - 1; i >= 0; i--) {
    const c = mapped[i];
    if (c.endMs - c.startMs >= Math.ceil(1000 / audit.fps)) continue;
    const next = mapped[i + 1], prev = mapped[i - 1];
    const fits = row => row && row.part === c.part && [...row.text, ...c.text].length <= 13;
    if (fits(next) && next.startMs - c.endMs <= 150) {
      next.text = c.text + next.text;
      next.startMs = c.startMs;
    } else if (fits(prev) && c.startMs - prev.endMs <= 150) {
      prev.text += c.text;
      prev.endMs = c.endMs;
    } else throw new Error("DBS 剪点覆盖字幕且无法安全并入相邻字幕，已停止");
    mapped.splice(i, 1);
  }
  if (mapped.map(c => c.text).join("") !== captions.map(c => c.text).join("")) {
    throw new Error("DBS 字幕文字校验失败");
  }
  return {plan: {...plan, timeline, outputDurationMs: audit.outputDurationMs}, captions: mapped};
}
