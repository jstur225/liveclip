/**
 * 正式成片直接沿用飞书标题作为文件名，不再额外拼接流水号。
 * Windows 不允许的文件名字符仍需替换，避免渲染落盘失败。
 */
export function renderedVideoBaseName(clip) {
  return String(clip?.feishuTitle || clip?.title || "clip")
    .replace(/[\\/:*?"<>|]/g, "_")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/^[. ]+|[. ]+$/g, "")
    .slice(0, 50) || "clip";
}
