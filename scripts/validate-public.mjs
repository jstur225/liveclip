#!/usr/bin/env node
import { execFile } from "node:child_process";
import { readFile } from "node:fs/promises";
import { dirname, extname, relative, resolve } from "node:path";
import { promisify } from "node:util";
import { fileURLToPath } from "node:url";

const run = promisify(execFile);
const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const forbiddenExtensions = new Set([
  ".mp4", ".mov", ".flv", ".mkv", ".mp3", ".wav", ".m4a", ".srt", ".vtt",
]);
const allowedShowcases = new Set([
  "examples/01-transferable-skills.mp4",
  "examples/02-compare-ai-tools.mp4",
]);
const patterns = [
  /(?:api[_-]?key|access[_-]?token|secret[_-]?key)[ \t]*[:=][ \t]*["']?[A-Za-z0-9_\-]{16,}/i,
];

// Ask Git for the publishable tree.  This deliberately excludes .env,
// virtual environments, models, source media, jobs and rendered output via
// .gitignore instead of recursively reading every runtime byte on disk.
const { stdout } = await run("git", [
  "ls-files", "--cached", "--others", "--exclude-standard", "-z",
], { cwd: root, encoding: "buffer", maxBuffer: 32 * 1024 * 1024 });
const paths = stdout.toString("utf8").split("\0").filter(Boolean);

const errors = [];
for (const path of paths) {
  const normalized = path.replaceAll("\\", "/");
  if (/^\.env(?:\.|$)/.test(normalized) && normalized !== ".env.example") {
    errors.push(`${normalized}: environment file is not publishable`);
    continue;
  }
  if (forbiddenExtensions.has(extname(normalized).toLowerCase())
      && !allowedShowcases.has(normalized)) {
    errors.push(`${normalized}: media and transcript fixtures are not publishable`);
    continue;
  }
  const content = await readFile(resolve(root, path), "utf8").catch(() => "");
  if (patterns.some(pattern => pattern.test(content))) {
    errors.push(`${normalized}: possible credential`);
  }
}

if (errors.length) {
  console.error(errors.join("\n"));
  process.exit(1);
}
console.log(`Public tree validated: ${paths.length} files, no credentials or media fixtures found`);
