#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""飞书终稿后的标题语义分行与标黄编译。

Agent 只决定怎么分行和标哪个词；字号、坐标与逐行 80% 宽度由渲染器实测。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import time
from pathlib import Path

from .config import FFPROBE_BIN, ensure_utf8_stdout
from .core.job import advance_stage, job_dir, read_manifest, update_manifest
from .core.utils import atomic_write, read_json, run_cmd, write_json
from .title_policy import title_disabled


TASK_JSON = "title-layout-task.json"
TASK_MD = "title-layout-task.md"
PROPOSALS_JSON = "title-layout-proposals.json"
SELECTION_JSON = "title-layout-selection.json"
RENDER_LAYOUT_PLAN_JSON = "render-layout-plan.json"
POLICY_VERSION = "deterministic-8-single-9-double-semantic-split-v4"
PORTRAIT_SINGLE_LINE_MAX_CHARS = 8
MIN_TWO_LINE_CHARS = 4
MAX_TWO_LINE_IMBALANCE = 3
PUNCT_RE = re.compile(
    r"[\s，。！？、；：,.!?;:‘’“”'\"()\[\]【】《》…—~·]+"
)
BAD_HIGHLIGHT_RE = re.compile(r"(?:为什么|怎么|是不是|是否|[吗么呢？?])")


class TitleLayoutError(RuntimeError):
    """标题语义布局不能无歧义地编译。"""


def _fingerprint(value) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def max_title_lines(width: int, height: int) -> int:
    """横屏顶部安全区无法容纳两行各自 80% 宽的大标题。"""
    return 1 if int(width) >= int(height) else 2


def display_video_geometry(width: int, height: int, rotation: float = 0) -> tuple[int, int]:
    """把编码尺寸换算为播放器实际显示尺寸。"""
    normalized = round(float(rotation)) % 360
    if normalized in {90, 270}:
        return int(height), int(width)
    return int(width), int(height)


def _stream_rotation(stream: dict) -> float:
    for side_data in stream.get("side_data_list") or []:
        if side_data.get("rotation") is not None:
            try:
                return float(side_data["rotation"])
            except (TypeError, ValueError):
                pass
    try:
        return float((stream.get("tags") or {}).get("rotate", 0))
    except (TypeError, ValueError):
        return 0


def _video_geometry(manifest: dict) -> dict:
    source_path = str(manifest.get("sourcePath") or "").strip()
    if not source_path:
        raise TitleLayoutError("批次缺少源视频路径，无法确定标题行数")
    if source_path.startswith("feishu-legacy:"):
        raise TitleLayoutError(
            "legacy 镜像的 sourcePath 是占位符；请先确认真实源视频并写回 manifest")
    source = Path(source_path).expanduser().resolve()
    if not source.is_file():
        raise TitleLayoutError(f"源视频路径不存在或不是文件：{source}")
    proc = run_cmd([
        str(FFPROBE_BIN), "-v", "error", "-select_streams", "v:0",
        "-show_streams", "-of", "json", str(source),
    ], capture=True)
    try:
        stream = json.loads(proc.stdout.decode("utf-8"))["streams"][0]
        storage_width = int(stream["width"])
        storage_height = int(stream["height"])
        rotation = _stream_rotation(stream)
        width, height = display_video_geometry(
            storage_width, storage_height, rotation)
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
        raise TitleLayoutError("无法读取源视频画幅，拒绝猜测标题行数") from None
    return {
        "width": width,
        "height": height,
        "storageWidth": storage_width,
        "storageHeight": storage_height,
        "rotation": rotation,
        "orientation": "landscape" if width >= height else "portrait",
        "maxTitleLines": max_title_lines(width, height),
    }


def _visible_length(value: str) -> int:
    return len(PUNCT_RE.sub("", str(value or "")))


def required_title_line_count(title: str, *, max_lines: int) -> int:
    """Choose line count deterministically; the Agent only chooses the split."""
    if title_disabled(title):
        return 0
    if int(max_lines) <= 1:
        return 1
    return 1 if _visible_length(title) <= PORTRAIT_SINGLE_LINE_MAX_CHARS else 2


def _load_approved(batch_id: str) -> tuple:
    directory = job_dir(batch_id)
    approved_path = directory / "subtitle-approved-plan.json"
    if not approved_path.exists():
        raise TitleLayoutError(
            "缺少 subtitle-approved-plan.json，请先完成字幕回读")
    approved = read_json(approved_path)
    fingerprint = _fingerprint(approved)
    manifest = read_manifest(batch_id)
    expected = (manifest.get("artifacts") or {}).get(
        "subtitleApprovedPlanFingerprint")
    if expected != fingerprint:
        raise TitleLayoutError("字幕批准计划指纹不一致，拒绝生成标题布局")
    return directory, approved, fingerprint


def build_layout_task(plan: list[dict], *, batch_id: str, plan_fp: str,
                      geometry: dict, fingerprint_field="approvedPlanFingerprint") -> dict:
    """Shared semantic layout instructions for formal and unapproved drafts."""
    items = []
    for item in plan:
        title = str(item.get("title") or "").strip()
        items.append({
            "index": int(item["index"]),
            "title": title,
            "visibleTitleLength": _visible_length(title),
            "requiredLineCount": required_title_line_count(
                title, max_lines=geometry["maxTitleLines"]),
            "coreViewpoint": str(item.get("coreViewpoint") or "").strip(),
            "keywords": list(item.get("keywords") or []),
            "titleAudit": copy.deepcopy(item.get("titleAudit") or {}),
        })
    return {
        "version": 1,
        "batchId": batch_id,
        fingerprint_field: plan_fp,
        "policyVersion": POLICY_VERSION,
        "videoGeometry": geometry,
        "instructions": {
            "lineCount": (
                "横屏素材固定1行" if geometry["maxTitleLines"] == 1
                else "竖屏标题1~8个有效字符固定1行，9个及以上固定2行"),
            "reconstruction": "lines 拼接后必须逐字等于飞书标题；标题留空或填写“不需要渲染标题”时，lines 必须为空数组，且不填写标黄词",
            "semanticSplit": (
                "按语义短语分行，不拆开固定词组；双行每行至少4个有效字符，"
                "两行字数差不超过3"),
            "highlight": "只标一个2~8字的完整重点词，不标问句尾巴",
            "geometry": "Agent 不输出字号；渲染器将每行独立实测到画布80%",
        },
        "items": items,
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def prepare_task(batch_id: str) -> dict:
    manifest = read_manifest(batch_id)
    if manifest.get("stage") not in {"subtitle_approved", "layout_ready"}:
        raise TitleLayoutError(
            f"批次 {batch_id} 当前 stage={manifest.get('stage')}，"
            "标题布局只允许在 subtitle_approved/layout_ready 生成")
    directory, approved, approved_fp = _load_approved(batch_id)
    geometry = _video_geometry(manifest)
    task = build_layout_task(approved, batch_id=batch_id, plan_fp=approved_fp, geometry=geometry)
    items = task["items"]
    existing_by_index = {}
    existing_path = directory / SELECTION_JSON
    if existing_path.exists():
        existing = read_json(existing_path)
        if (existing.get("approvedPlanFingerprint") == approved_fp
                and existing.get("policyVersion") == POLICY_VERSION):
            existing_by_index = {
                int(item["index"]): item for item in existing.get("items") or []}
    proposals = {
        "version": 1,
        "batchId": batch_id,
        "approvedPlanFingerprint": approved_fp,
        "policyVersion": POLICY_VERSION,
        "items": [{
            "index": item["index"],
            "lines": list(existing_by_index.get(item["index"], {}).get("lines") or []),
            "highlightPhrase": str(existing_by_index.get(
                item["index"], {}).get("highlightPhrase") or ""),
            "reason": str(existing_by_index.get(
                item["index"], {}).get("reason") or ""),
        } for item in items],
    }
    write_json(directory / TASK_JSON, task)
    write_json(directory / PROPOSALS_JSON, proposals)
    md_lines = [
        f"# 标题布局任务｜{batch_id}", "",
        f"- 人工终稿指纹：{approved_fp}", "",
        "严格按 requiredLineCount 输出行数，并填写一个精确标黄词；requiredLineCount=0 表示标题已关闭，lines 和标黄词都必须留空。不要输出字号或坐标。", "",
    ]
    for item in items:
        md_lines += [
            f"## D{item['index']}｜{item['title']}", "",
            f"- 有效字符数：{item['visibleTitleLength']}",
            f"- 必须行数：{item['requiredLineCount']}",
            f"- 核心观点：{item['coreViewpoint']}",
            f"- 关键词：{' / '.join(item['keywords'])}", "",
        ]
    atomic_write(directory / TASK_MD, "\n".join(md_lines))
    return task


def validate_layout_payload(payload: dict, approved: list[dict], *,
                            batch_id: str, approved_fp: str,
                            max_lines: int = 2,
                            fingerprint_field="approvedPlanFingerprint") -> list[dict]:
    if payload.get("batchId") != batch_id:
        raise TitleLayoutError("标题布局 batchId 不匹配")
    if payload.get(fingerprint_field) != approved_fp:
        raise TitleLayoutError("标题布局对应的飞书终稿已经变化")
    if payload.get("policyVersion") != POLICY_VERSION:
        raise TitleLayoutError("标题布局策略版本已经变化，请重新生成任务")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise TitleLayoutError("标题布局 items 必须是数组")
    approved_by_index = {int(item["index"]): item for item in approved}
    result, seen = [], set()
    for raw in raw_items:
        try:
            index = int(raw["index"])
        except (KeyError, TypeError, ValueError):
            raise TitleLayoutError("标题布局包含无效 index") from None
        if index in seen:
            raise TitleLayoutError(f"标题布局包含重复 D{index}")
        base = approved_by_index.get(index)
        if not base:
            raise TitleLayoutError(f"标题布局 D{index} 不在批准计划中")
        title = str(base.get("title") or "").strip()
        disabled = title_disabled(title)
        required_lines = required_title_line_count(title, max_lines=max_lines)
        lines = raw.get("lines")
        if not isinstance(lines, list) or len(lines) != required_lines:
            raise TitleLayoutError(
                f"D{index} 标题有 {_visible_length(title)} 个有效字符，"
                f"当前画幅必须是{required_lines}行")
        lines = [str(line).strip() for line in lines]
        phrase = str(raw.get("highlightPhrase") or "").strip()
        reason = str(raw.get("reason") or "").strip()
        if disabled:
            if phrase:
                raise TitleLayoutError(f"D{index} 已关闭标题，不能填写标黄词")
            result.append({
                "index": index,
                "title": title,
                "lines": [],
                "requiredLineCount": 0,
                "highlightPhrase": "",
                "reason": reason,
            })
            seen.add(index)
            continue
        if any(not line for line in lines):
            raise TitleLayoutError(f"D{index} 标题行不能为空")
        if "".join(lines) != title:
            raise TitleLayoutError(
                f"D{index} 标题分行拼接后不等于飞书标题：{title}")
        if len(lines) == 2:
            line_lengths = [_visible_length(line) for line in lines]
            if any(length < MIN_TWO_LINE_CHARS for length in line_lengths):
                raise TitleLayoutError(
                    f"D{index} 两行标题每行至少需要{MIN_TWO_LINE_CHARS}个有效字")
            if abs(line_lengths[0] - line_lengths[1]) > MAX_TWO_LINE_IMBALANCE:
                raise TitleLayoutError(
                    f"D{index} 两行标题有效字数差不能超过"
                    f"{MAX_TWO_LINE_IMBALANCE}：{line_lengths[0]} / {line_lengths[1]}")
        phrase_length = _visible_length(phrase)
        if not 2 <= phrase_length <= 8 or PUNCT_RE.search(phrase):
            raise TitleLayoutError(
                f"D{index} 标黄词必须是2~8个无标点的字")
        if BAD_HIGHLIGHT_RE.search(phrase):
            raise TitleLayoutError(
                f"D{index} 标黄词不能是问句尾巴：{phrase}")
        containing = [line for line in lines if phrase in line]
        if len(containing) != 1:
            raise TitleLayoutError(
                f"D{index} 标黄词必须完整落在唯一一行中：{phrase}")
        if _visible_length(reason) < 4:
            raise TitleLayoutError(
                f"D{index} 缺少语义分行/标黄理由")
        result.append({
            "index": index,
            "title": title,
            "lines": lines,
            "requiredLineCount": required_lines,
            "highlightPhrase": phrase,
            "reason": reason,
        })
        seen.add(index)
    missing = sorted(set(approved_by_index) - seen)
    if missing:
        raise TitleLayoutError(
            "标题布局缺少：" + "、".join(f"D{i}" for i in missing))
    return sorted(result, key=lambda item: item["index"])


def apply_proposals(batch_id: str, *, dry_run: bool = False) -> dict:
    manifest = read_manifest(batch_id)
    if manifest.get("stage") not in {"subtitle_approved", "layout_ready"}:
        raise TitleLayoutError(
            f"批次 {batch_id} 当前 stage={manifest.get('stage')}，"
            "只能在 subtitle_approved/layout_ready 应用标题布局")
    directory, approved, approved_fp = _load_approved(batch_id)
    geometry = _video_geometry(manifest)
    proposal_path = directory / PROPOSALS_JSON
    if not proposal_path.exists():
        raise TitleLayoutError(
            f"缺少 {PROPOSALS_JSON}，请先运行 prepare")
    items = validate_layout_payload(
        read_json(proposal_path), approved,
        batch_id=batch_id, approved_fp=approved_fp,
        max_lines=geometry["maxTitleLines"])
    selection = {
        "version": 1,
        "batchId": batch_id,
        "approvedPlanFingerprint": approved_fp,
        "policyVersion": POLICY_VERSION,
        "items": items,
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    layout_by_index = {item["index"]: item for item in items}
    render_plan = copy.deepcopy(approved)
    for clip in render_plan:
        layout = layout_by_index[int(clip["index"])]
        clip["titleLines"] = layout["lines"]
        clip["titleRequiredLineCount"] = layout["requiredLineCount"]
        clip["titleHighlightPhrase"] = layout["highlightPhrase"]
        clip["titleLayoutReason"] = layout["reason"]
        clip["titleLayoutPolicyVersion"] = POLICY_VERSION
    selection_fp = _fingerprint(selection)
    render_plan_fp = _fingerprint(render_plan)
    summary = {
        "batchId": batch_id,
        "items": len(items),
        "approvedPlanFingerprint": approved_fp,
        "titleLayoutSelectionFingerprint": selection_fp,
        "renderLayoutPlanFingerprint": render_plan_fp,
        "dryRun": dry_run,
    }
    if dry_run:
        return summary
    write_json(directory / SELECTION_JSON, selection)
    write_json(directory / RENDER_LAYOUT_PLAN_JSON, render_plan)
    artifacts = {
        "titleLayoutTask": TASK_JSON,
        "titleLayoutSelection": SELECTION_JSON,
        "titleLayoutSelectionFingerprint": selection_fp,
        "renderLayoutPlan": RENDER_LAYOUT_PLAN_JSON,
        "renderLayoutPlanFingerprint": render_plan_fp,
        "titleLayoutPolicyVersion": POLICY_VERSION,
    }
    if manifest.get("stage") == "subtitle_approved":
        advance_stage(batch_id, "layout_ready", artifacts=artifacts)
    else:
        update_manifest(batch_id, stage="layout_ready", status="ok",
                        artifacts=artifacts)
    return summary


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(
        description="飞书终稿后的标题语义分行与标黄")
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare", help="生成 Agent 任务和提案骨架")
    prepare.add_argument("--job", required=True)
    apply = sub.add_parser("apply", help="校验提案并编译渲染布局计划")
    apply.add_argument("--job", required=True)
    apply.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.command == "prepare":
        result = prepare_task(args.job)
        print(f"[标题布局] 已生成 {len(result['items'])} 条任务：{TASK_JSON}")
        return 0
    result = apply_proposals(args.job, dry_run=args.dry_run)
    label = "预检通过" if args.dry_run else "已进入 layout_ready"
    print(f"[标题布局] {label}：{result['items']} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
