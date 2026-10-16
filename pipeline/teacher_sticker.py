#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Choose one adaptive-but-immutable teacher sticker placement per clip.

The account selects only the visual asset. Representative frames let the
agent classify the primary person as left/center/right; that classification
selects the opposite side once, before rendering. No runtime tracking,
timeline, or animation data is produced.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import struct
import subprocess
import time
from pathlib import Path

from .config import FFMPEG_BIN, FFPROBE_BIN, ROOT, ensure_utf8_stdout
from .core.job import job_dir, read_manifest, update_manifest
from .core.utils import atomic_write, read_json, write_json


SCHEMA_VERSION = 2
POLICY_VERSION = "teacher-sticker-static-opposite-subject-v2"
ARTIFACT_NAME = "teacher-sticker-layout.json"
TASK_JSON = "teacher-sticker-task.json"
TASK_MD = "teacher-sticker-task.md"
PROPOSALS_JSON = "teacher-sticker-proposals.json"
FRAME_DIR = "teacher-sticker-frames"
ASSET_DIR = ROOT / "assets" / "teacher-stickers"
SUBJECT_POSITIONS = {"left", "center", "right"}

# The account decides the artwork and approved display size only.
# Horizontal placement is deliberately absent from this mapping.
ASSET_BY_ACCOUNT = {
    "商学院商业号": {
        "assetId": "business", "file": "business.png",
        "widthRatio": 380 / 1080, "topRatio": 1030 / 1920,
    },
    "研究院星座号": {
        "assetId": "astrology", "file": "astrology.png",
        "widthRatio": 390 / 1080, "topRatio": 1000 / 1920,
    },
}


class TeacherStickerError(RuntimeError):
    """The account, visual evidence, proposal, or fixed layout is invalid."""


def _fingerprint(value: object) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _png_info(path: Path) -> dict:
    """Read PNG dimensions and require a direct alpha channel."""
    try:
        with path.open("rb") as handle:
            header = handle.read(33)
    except OSError as error:
        raise TeacherStickerError(f"无法读取老师介绍贴片：{path}") from error
    if (len(header) < 33 or header[:8] != b"\x89PNG\r\n\x1a\n"
            or header[12:16] != b"IHDR"):
        raise TeacherStickerError(f"老师介绍贴片不是有效 PNG：{path}")
    width, height = struct.unpack(">II", header[16:24])
    color_type = header[25]
    if width <= 0 or height <= 0:
        raise TeacherStickerError(f"老师介绍贴片尺寸无效：{path}")
    if color_type not in {4, 6}:
        raise TeacherStickerError(f"老师介绍贴片必须直接包含透明通道：{path}")
    return {"width": width, "height": height}


def resolve_account_asset(accounts: object) -> dict:
    """Map the required single account field to artwork, never to a side."""
    if not isinstance(accounts, list) or len(accounts) != 1:
        raise TeacherStickerError("适用账号必须且只能包含一个账号")
    account = str(accounts[0] or "").strip()
    configured = ASSET_BY_ACCOUNT.get(account)
    if configured is None:
        raise TeacherStickerError(f"没有老师介绍贴片的适用账号：{account or '空'}")
    path = (ASSET_DIR / configured["file"]).resolve()
    try:
        path.relative_to(ASSET_DIR.resolve())
    except ValueError:
        raise TeacherStickerError("老师介绍贴片路径越出资源目录") from None
    if not path.is_file():
        raise TeacherStickerError(f"缺少老师介绍贴片：{path}")
    info = _png_info(path)
    return {
        "account": account,
        "assetId": configured["assetId"],
        "assetPath": path.relative_to(ROOT).as_posix(),
        "assetSha256": _file_sha256(path),
        "nativeWidth": info["width"], "nativeHeight": info["height"],
        "configuredWidthRatio": configured["widthRatio"],
        "configuredTopRatio": configured["topRatio"],
    }


def sticker_anchor_for_subject(subject_position: str) -> str:
    """Person left -> sticker right; right/center -> sticker left."""
    value = str(subject_position or "").strip().lower()
    if value not in SUBJECT_POSITIONS:
        raise TeacherStickerError(f"无效人物位置：{subject_position}")
    return "right-middle" if value == "left" else "left-middle"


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
        return 0.0


def _video_geometry(source: Path) -> dict:
    try:
        proc = subprocess.run([
            str(FFPROBE_BIN), "-v", "error", "-select_streams", "v:0",
            "-show_streams", "-of", "json", str(source),
        ], check=True, capture_output=True, timeout=60)
        stream = json.loads(proc.stdout.decode("utf-8"))["streams"][0]
        storage_width = int(stream["width"])
        storage_height = int(stream["height"])
        rotation = round(_stream_rotation(stream)) % 360
    except (OSError, subprocess.SubprocessError, KeyError, IndexError,
            TypeError, ValueError, json.JSONDecodeError):
        raise TeacherStickerError(f"无法读取视频画幅：{source}") from None
    if rotation in {90, 270}:
        display_width, display_height = storage_height, storage_width
    else:
        display_width, display_height = storage_width, storage_height
    if display_height > display_width:
        canvas_width, canvas_height = 1080, 1920
    else:
        canvas_width, canvas_height = 1920, 1080
    return {"canvasWidth": canvas_width, "canvasHeight": canvas_height}


def choose_static_placement(asset: dict, canvas_width: int,
                            canvas_height: int, anchor: str) -> dict:
    """Turn a pre-render subject decision into one immutable placement."""
    if anchor not in {"left-middle", "right-middle"}:
        raise TeacherStickerError(f"未知老师介绍贴片锚点：{anchor}")
    short_edge = min(canvas_width, canvas_height)
    safe_top = round(canvas_height * 0.40)
    safe_bottom = round(canvas_height * 0.69)
    safe_height = safe_bottom - safe_top
    max_width_for_safe_height = max(
        1, safe_height * int(asset["nativeWidth"]) // int(asset["nativeHeight"]))
    sticker_width = min(
        int(asset["nativeWidth"]),
        round(short_edge * float(asset["configuredWidthRatio"])),
        max_width_for_safe_height,
    )
    sticker_height = round(
        sticker_width * int(asset["nativeHeight"]) / int(asset["nativeWidth"]))
    margin_x = round(canvas_width * 0.05)
    x = (margin_x if anchor == "left-middle"
         else canvas_width - margin_x - sticker_width)
    y = round(canvas_height * float(asset["configuredTopRatio"]))
    # Keep clear of the title block above and the normal subtitle band below.
    y = max(safe_top, y)
    y = min(y, safe_bottom - sticker_height)
    if (x < 0 or y < 0 or x + sticker_width > canvas_width
            or y + sticker_height > canvas_height):
        raise TeacherStickerError("老师介绍贴片固定位置越出画布")
    return {
        "placementMode": "per-clip-static", "positionChanges": 0,
        "x": x, "y": y, "width": sticker_width, "height": sticker_height,
        "anchor": anchor,
        "widthRatioOfShortEdge": round(sticker_width / short_edge, 4),
    }


def _source_identity(manifest: dict, source: Path) -> dict:
    default_source = Path(str(manifest.get("sourcePath") or "")).expanduser().resolve()
    recorded = (manifest.get("orchestration") or {}).get("sourceFingerprint")
    if source == default_source and isinstance(recorded, dict) and recorded.get("sha256"):
        return recorded
    try:
        stat = source.stat()
    except OSError:
        raise TeacherStickerError(f"素材路径不存在：{source}") from None
    return {
        "kind": "file-stat", "path": str(source),
        "sizeBytes": stat.st_size, "mtimeNs": stat.st_mtime_ns,
    }


def _layout_inputs(batch_id: str, manifest: dict | None = None) -> tuple:
    manifest = manifest or read_manifest(batch_id)
    directory = job_dir(batch_id)
    plan_path = directory / "render-layout-plan.json"
    if not plan_path.is_file():
        raise TeacherStickerError("缺少 render-layout-plan.json，请先完成标题布局")
    plan = read_json(plan_path)
    if not isinstance(plan, list) or not plan:
        raise TeacherStickerError("标题渲染计划为空")
    plan_fp = _fingerprint(plan)
    expected_fp = (manifest.get("artifacts") or {}).get("renderLayoutPlanFingerprint")
    if expected_fp != plan_fp:
        raise TeacherStickerError("标题渲染计划指纹不一致，拒绝规划贴片")
    source = Path(str(manifest.get("sourcePath") or "")).expanduser().resolve()
    if not source.is_file():
        raise TeacherStickerError(f"素材路径不存在：{source}")
    return directory, plan, plan_fp, source


def _item_source(item: dict, default_source: Path) -> Path:
    source = Path(str(item.get("sourceFile") or default_source)).expanduser().resolve()
    if not source.is_file():
        raise TeacherStickerError(f"D{item.get('index')} 素材路径不存在：{source}")
    return source


def _clip_range_ms(item: dict, directory: Path) -> tuple[int, int]:
    subtitles = item.get("approvedSubtitles") or []
    starts = [int(row["sourceStartMs"]) for row in subtitles
              if row.get("sourceStartMs") is not None]
    ends = [int(row["sourceEndMs"]) for row in subtitles
            if row.get("sourceEndMs") is not None]
    if starts and ends and max(ends) > min(starts):
        return min(starts), max(ends)
    source_path = directory / "semantic-source.json"
    if source_path.is_file():
        payload = read_json(source_path)
        utterances = ((payload.get("result") or {}).get("utterances")
                      or payload.get("utterances"))
        try:
            first = utterances[int(item["startUtteranceIndex"])]
            last = utterances[int(item["endUtteranceIndex"])]
            start, end = int(first["start_time"]), int(last["end_time"])
            if end > start:
                return start, end
        except (KeyError, IndexError, TypeError, ValueError):
            pass
    raise TeacherStickerError(f"D{item.get('index')} 无法确定代表帧时间范围")


def _sample_times(start_ms: int, end_ms: int) -> list[int]:
    duration = end_ms - start_ms
    if duration <= 0:
        raise TeacherStickerError("代表帧时间范围无效")
    values = [start_ms + round(duration * ratio)
              for ratio in (0.20, 0.50, 0.80)]
    return sorted(set(min(end_ms - 1, max(start_ms, value)) for value in values))


def _extract_frame(source: Path, at_ms: int, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run([
            str(FFMPEG_BIN), "-y", "-loglevel", "error",
            "-ss", f"{at_ms / 1000:.3f}", "-i", str(source),
            "-frames:v", "1", "-vf", "scale=540:-2", "-q:v", "3",
            str(output),
        ], check=True, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        raise TeacherStickerError(
            f"无法抽取人物位置代表帧：{source} @ {at_ms}ms") from None
    if not output.is_file() or output.stat().st_size <= 0:
        raise TeacherStickerError(f"人物位置代表帧为空：{output}")


def _existing_proposals(directory: Path, batch_id: str,
                        plan_fp: str) -> dict[int, dict]:
    path = directory / PROPOSALS_JSON
    if not path.is_file():
        return {}
    try:
        payload = read_json(path)
        if (payload.get("batchId") != batch_id
                or payload.get("renderLayoutPlanFingerprint") != plan_fp
                or payload.get("policyVersion") != POLICY_VERSION):
            return {}
        return {int(item["index"]): item for item in payload.get("items") or []}
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return {}


def prepare_task(batch_id: str) -> dict:
    """Extract representative frames and create a visual placement task."""
    manifest = read_manifest(batch_id)
    if manifest.get("stage") != "layout_ready":
        raise TeacherStickerError(
            f"批次 {batch_id} 当前 stage={manifest.get('stage')}，"
            "老师介绍贴片只允许在 layout_ready 规划")
    directory, plan, plan_fp, default_source = _layout_inputs(batch_id, manifest)
    previous = _existing_proposals(directory, batch_id, plan_fp)
    task_items, proposal_items = [], []
    frame_root = directory / FRAME_DIR
    for item in plan:
        index = int(item["index"])
        asset = resolve_account_asset(item.get("account"))
        source = _item_source(item, default_source)
        start_ms, end_ms = _clip_range_ms(item, directory)
        frames = []
        for number, at_ms in enumerate(_sample_times(start_ms, end_ms), 1):
            frame_path = frame_root / f"D{index}" / f"frame-{number}.jpg"
            _extract_frame(source, at_ms, frame_path)
            frames.append({
                "timeMs": at_ms, "path": str(frame_path.resolve()),
                "sha256": _file_sha256(frame_path),
            })
        task_items.append({
            "index": index, "title": str(item.get("title") or ""),
            "account": asset["account"], "assetId": asset["assetId"],
            "frameEvidence": frames,
        })
        old = previous.get(index) or {}
        proposal_items.append({
            "index": index,
            "disabled": old.get("disabled") is True,
            "subjectPosition": str(old.get("subjectPosition") or ""),
            "confidence": str(old.get("confidence") or ""),
            "reason": str(old.get("reason") or ""),
        })
    task = {
        "version": 1, "batchId": batch_id,
        "renderLayoutPlanFingerprint": plan_fp,
        "policyVersion": POLICY_VERSION,
        "instructions": {
            "primarySubject": "以主讲人物的脸和上半身中心为准，综合三张代表帧判断典型位置",
            "left": "主讲人物典型中心位于画面左侧三分之一",
            "center": "主讲人物典型中心位于画面中间三分之一；不明确时也选 center",
            "right": "主讲人物典型中心位于画面右侧三分之一",
            "placement": "人物偏左贴片放右；人物偏右贴片放左；人物居中贴片优先放左",
            "immutable": "每条只作一次判断，禁止输出时间段、轨迹或关键帧",
        },
        "items": task_items,
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    proposals = {
        "version": 1, "batchId": batch_id,
        "renderLayoutPlanFingerprint": plan_fp,
        "policyVersion": POLICY_VERSION,
        "items": proposal_items,
    }
    write_json(directory / TASK_JSON, task)
    write_json(directory / PROPOSALS_JSON, proposals)
    lines = [
        f"# 老师介绍贴片人物位置任务｜{batch_id}", "",
        "逐条查看三张代表帧，只判断主讲人物的典型水平位置。", "",
        "- 人物偏左：`subjectPosition=left`，系统把贴片固定在右侧。",
        "- 人物偏右：`subjectPosition=right`，系统把贴片固定在左侧。",
        "- 人物居中或不明确：`subjectPosition=center`，系统优先把贴片固定在左侧。",
        "- 账号只决定贴图样式，不参与左右位置判断。",
        "- 填写 confidence（high/medium/low）和简短 reason；不要填写坐标。",
        "- 需要删除某条贴片时，填写 `disabled: true`；此时无需填写人物位置、confidence 或 reason。", "",
    ]
    for task_item in task_items:
        lines += [
            f"## D{task_item['index']}｜{task_item['title']}", "",
            f"- 账号：{task_item['account']}",
            f"- 贴图样式：{task_item['assetId']}", "",
        ]
        for number, frame in enumerate(task_item["frameEvidence"], 1):
            frame_link = Path(frame["path"]).as_posix()
            lines += [
                f"代表帧 {number}（{frame['timeMs']}ms）：",
                f"![D{task_item['index']}-frame-{number}](<{frame_link}>)", "",
            ]
    atomic_write(directory / TASK_MD, "\n".join(lines))
    return task


def _validate_proposals(payload: dict, plan: list[dict], *,
                        batch_id: str, plan_fp: str) -> list[dict]:
    if payload.get("batchId") != batch_id:
        raise TeacherStickerError("贴片位置提案 batchId 不匹配")
    if payload.get("renderLayoutPlanFingerprint") != plan_fp:
        raise TeacherStickerError("贴片位置提案对应的标题计划已经变化")
    if payload.get("policyVersion") != POLICY_VERSION:
        raise TeacherStickerError("贴片位置提案策略版本已过期")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise TeacherStickerError("贴片位置提案 items 必须是数组")
    expected = {int(item["index"]) for item in plan}
    result, seen = [], set()
    for raw in raw_items:
        try:
            index = int(raw["index"])
        except (KeyError, TypeError, ValueError):
            raise TeacherStickerError("贴片位置提案包含无效 index") from None
        if index in seen or index not in expected:
            raise TeacherStickerError(f"贴片位置提案包含重复或未知 D{index}")
        if raw.get("disabled") is True:
            result.append({"index": index, "disabled": True})
            seen.add(index)
            continue
        subject_position = str(raw.get("subjectPosition") or "").strip().lower()
        if subject_position not in SUBJECT_POSITIONS:
            raise TeacherStickerError(
                f"D{index} subjectPosition 必须是 left、center 或 right")
        confidence = str(raw.get("confidence") or "").strip().lower()
        if confidence not in {"high", "medium", "low"}:
            raise TeacherStickerError(
                f"D{index} confidence 必须是 high、medium 或 low")
        reason = str(raw.get("reason") or "").strip()
        if len(reason) < 4:
            raise TeacherStickerError(f"D{index} 缺少人物位置判断理由")
        result.append({
            "index": index, "subjectPosition": subject_position,
            "confidence": confidence, "reason": reason,
        })
        seen.add(index)
    missing = sorted(expected - seen)
    if missing:
        raise TeacherStickerError(
            "贴片位置提案缺少：" + "、".join(f"D{i}" for i in missing))
    return sorted(result, key=lambda item: item["index"])


def artifact_fingerprint(payload: dict) -> str:
    return _fingerprint(payload)


def artifact_is_current(batch_id: str, manifest: dict | None = None) -> bool:
    manifest = manifest or read_manifest(batch_id)
    path = job_dir(batch_id) / ARTIFACT_NAME
    if not path.is_file():
        return False
    try:
        payload = read_json(path)
        _, plan, plan_fp, default_source = _layout_inputs(batch_id, manifest)
        expected_by_index = {int(base["index"]): base for base in plan}
        actual_items = payload.get("items") or []
        actual_by_index = {int(item["index"]): item for item in actual_items}
        valid = (
            payload.get("schemaVersion") == SCHEMA_VERSION
            and payload.get("policyVersion") == POLICY_VERSION
            and payload.get("batchId") == batch_id
            and payload.get("renderLayoutPlanFingerprint") == plan_fp
            and set(actual_by_index) == set(expected_by_index)
        )
        if valid:
            for index, base in expected_by_index.items():
                item = actual_by_index[index]
                if item.get("placementMode") == "disabled":
                    valid = valid and int(item.get("positionChanges", -1)) == 0
                    continue
                asset = resolve_account_asset(base.get("account"))
                source = _item_source(base, default_source)
                expected = {
                    "account": asset["account"], "assetId": asset["assetId"],
                    "assetSha256": asset["assetSha256"],
                    "sourceIdentity": _source_identity(manifest, source),
                }
                subject = str(item.get("subjectPosition") or "")
                valid = valid and all(item.get(key) == value
                                      for key, value in expected.items())
                valid = valid and subject in SUBJECT_POSITIONS
                valid = valid and item.get("anchor") == sticker_anchor_for_subject(subject)
                valid = valid and item.get("placementMode") == "per-clip-static"
                valid = valid and int(item.get("positionChanges", -1)) == 0
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError,
            TeacherStickerError):
        return False
    expected_fp = (manifest.get("artifacts") or {}).get(
        "teacherStickerLayoutFingerprint")
    return bool(valid and expected_fp == artifact_fingerprint(payload))


def apply_proposals(batch_id: str, *, dry_run: bool = False) -> dict:
    """Validate visual decisions and compile immutable render coordinates."""
    manifest = read_manifest(batch_id)
    if manifest.get("stage") != "layout_ready":
        raise TeacherStickerError(
            f"批次 {batch_id} 当前 stage={manifest.get('stage')}，"
            "老师介绍贴片只允许在 layout_ready 规划")
    directory, plan, plan_fp, default_source = _layout_inputs(batch_id, manifest)
    proposal_path = directory / PROPOSALS_JSON
    if not proposal_path.is_file():
        raise TeacherStickerError(f"缺少 {PROPOSALS_JSON}，请先运行 prepare")
    decisions = _validate_proposals(
        read_json(proposal_path), plan, batch_id=batch_id, plan_fp=plan_fp)
    decisions_by_index = {item["index"]: item for item in decisions}
    geometry_cache: dict[Path, dict] = {}
    items = []
    for base in plan:
        index = int(base["index"])
        decision = decisions_by_index[index]
        if decision.get("disabled") is True:
            items.append({
                "index": index, "recordId": str(base.get("recordId") or ""),
                "placementMode": "disabled", "positionChanges": 0,
            })
            continue
        asset = resolve_account_asset(base.get("account"))
        source = _item_source(base, default_source)
        if source not in geometry_cache:
            geometry_cache[source] = _video_geometry(source)
        geometry = geometry_cache[source]
        anchor = sticker_anchor_for_subject(decision["subjectPosition"])
        placement = choose_static_placement(
            asset, int(geometry["canvasWidth"]),
            int(geometry["canvasHeight"]), anchor)
        items.append({
            "index": index, "recordId": str(base.get("recordId") or ""),
            **asset, **decision, **placement,
            "sourceIdentity": _source_identity(manifest, source),
            "canvasWidth": int(geometry["canvasWidth"]),
            "canvasHeight": int(geometry["canvasHeight"]),
        })
    payload = {
        "schemaVersion": SCHEMA_VERSION, "policyVersion": POLICY_VERSION,
        "batchId": batch_id, "renderLayoutPlanFingerprint": plan_fp,
        "items": items,
        "summary": {
            "items": len(items),
            "business": sum(item.get("assetId") == "business" for item in items),
            "astrology": sum(item.get("assetId") == "astrology" for item in items),
            "stickerLeft": sum(item.get("anchor") == "left-middle" for item in items),
            "stickerRight": sum(item.get("anchor") == "right-middle" for item in items),
            "positionChanges": 0,
        },
        "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    summary = copy.deepcopy(payload["summary"])
    summary.update({"batchId": batch_id, "dryRun": dry_run})
    if dry_run:
        return summary
    write_json(directory / ARTIFACT_NAME, payload)
    update_manifest(batch_id, artifacts={
        "teacherStickerTask": TASK_JSON,
        "teacherStickerProposals": PROPOSALS_JSON,
        "teacherStickerLayout": ARTIFACT_NAME,
        "teacherStickerLayoutFingerprint": artifact_fingerprint(payload),
        "teacherStickerPolicyVersion": POLICY_VERSION,
        "teacherStickerItems": len(items),
    })
    return summary


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(
        description="按代表帧为每条成片生成一个全程固定的老师介绍贴片布局")
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare", help="抽取代表帧并生成视觉判断任务")
    prepare.add_argument("--job", required=True, help="batch-id")
    apply = sub.add_parser("apply", help="校验人物位置提案并编译固定坐标")
    apply.add_argument("--job", required=True, help="batch-id")
    apply.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            task = prepare_task(args.job)
            print(f"[老师介绍贴片] 已抽取 {len(task['items'])} 条代表帧：{TASK_MD}")
            return 0
        summary = apply_proposals(args.job, dry_run=args.dry_run)
    except TeacherStickerError as error:
        print(f"❌ {error}")
        return 3
    label = "预检通过" if args.dry_run else "固定布局已生成"
    print(
        f"[老师介绍贴片] {label}：{summary['items']} 条，"
        f"贴片左侧 {summary['stickerLeft']}，右侧 {summary['stickerRight']}；"
        "每条全程不移动")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
