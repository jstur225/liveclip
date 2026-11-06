"""Canonical source cell: duration, source range, original filename, optional lineage."""
from __future__ import annotations

import math
from pathlib import PureWindowsPath

from .core.utils import ms_to_clock


def source_display(start_ms: int, end_ms: int, filename: str,
                   parent_batch_id: str | None = None) -> str:
    if start_ms < 0 or end_ms <= start_ms:
        raise ValueError("来源时间段必须为有效的正向范围")
    seconds = (end_ms - start_ms) / 1000
    duration = f"{math.ceil(seconds / 60)}分钟" if seconds >= 60 else f"{math.ceil(seconds)}秒"
    start, end = (ms_to_clock(value, with_ms=False) for value in (start_ms, end_ms))
    if start.startswith("00:") and end.startswith("00:"):
        start, end = start[3:], end[3:]
    name = PureWindowsPath(str(filename)).name
    if not name:
        raise ValueError("来源母片名称不能为空")
    label = f"{duration}丨{start}–{end}丨{name}"
    return label + (f"｜母批次 {parent_batch_id}" if parent_batch_id else "")


def source_from_manifest(manifest: dict, start_ms: int, end_ms: int) -> str:
    origin = (manifest.get("orchestration") or {}).get("origin") or {}
    filename = origin.get("originalFilename") or manifest.get("sourcePath") or ""
    parent = (manifest.get("derivation") or {}).get("parentBatchId")
    return source_display(start_ms, end_ms, filename, parent)
