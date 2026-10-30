#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Choose one independently reviewed, immutable sticker placement per clip.

The account selects only the visual asset and approved size. Representative
frames from the current video are reviewed against fixed candidate zones; one
sticker zone and one independent subtitle band are selected before rendering. No decision
is inherited from another video, and no runtime tracking or keyframes exist.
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
from .ip_profiles import profile_from_manifest


SCHEMA_VERSION = 9
POLICY_VERSION = "teacher-sticker-subtitle-below-sticker-v10"
ARTIFACT_NAME = "teacher-sticker-layout.json"
TASK_JSON = "teacher-sticker-task.json"
TASK_MD = "teacher-sticker-task.md"
PROPOSALS_JSON = "teacher-sticker-proposals.json"
FRAME_DIR = "teacher-sticker-frames"
SUBJECT_POSITIONS = {"left", "center", "right"}
FACE_BANDS = {"upper", "middle", "unknown"}
FACE_CLEARANCES = {"clear"}
PLACEMENT_ZONES = {
    "left-middle", "right-middle", "left-lower", "right-lower",
}
SUBTITLE_BANDS = {"standard", "raised", "high"}

# Each video independently selects one fixed, coordinate-free candidate zone.
# Teacher/account chooses artwork and size only; it never chooses position.
MIDDLE_ZONE_TOP_RATIO = 1000 / 1920
LOWER_ZONE_TOP_RATIO = 1250 / 1920
SUBTITLE_MARGIN_RATIOS = {
    "standard": 0.25,
    "raised": 0.30,
    "high": 0.35,
}
MINIMUM_FACE_GAP_RATIO = 0.05

# The account decides the artwork and approved display size only.
# Horizontal placement is deliberately absent from this mapping.
ASSET_BY_ACCOUNT = {
    "商学院商业号": {
        "assetId": "business", "rootRelativePath": (
            "assets/teacher-stickers/business.png"
        ),
        "widthRatio": 380 / 1080,
    },
    "研究院星座号": {
        "assetId": "astrology", "rootRelativePath": (
            "assets/teacher-stickers/astrology.png"
        ),
        "widthRatio": 390 / 1080,
    },
    "塔罗卡牌号": {
        "assetId": "honglian", "rootRelativePath": (
            "assets/teacher-stickers/honglian.png"
        ),
        "widthRatio": 430 / 1080,
    },
    "四柱八字号": {
        "assetId": "feiyi", "rootRelativePath": (
            "素材/菲一老师素材/贴片素材/5473496474347e2a466ab9d8ab54e56a.png"
        ),
        "widthRatio": 430 / 1080,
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
    relative_path = str(configured.get("rootRelativePath") or "").strip()
    if not relative_path:
        raise TeacherStickerError(f"老师介绍贴片未配置统一素材路径：{account}")
    path = (ROOT / relative_path).resolve()
    try:
        path.relative_to(ROOT.resolve())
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
    }


def sticker_anchor_for_subject(subject_position: str) -> str:
    """Person left -> sticker right; right/center -> sticker left."""
    value = str(subject_position or "").strip().lower()
    if value not in SUBJECT_POSITIONS:
        raise TeacherStickerError(f"无效人物位置：{subject_position}")
    return "right-middle" if value == "left" else "left-middle"


def allowed_anchors_for_subject(subject_position: str) -> set[str]:
    """Return legal fixed sides; a centered person may use either side."""
    value = str(subject_position or "").strip().lower()
    if value == "left":
        return {"right-middle"}
    if value == "right":
        return {"left-middle"}
    if value == "center":
        return {"left-middle", "right-middle"}
    raise TeacherStickerError(f"无效人物位置：{subject_position}")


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
                            canvas_height: int, placement_zone: str,
                            face_band: str = "unknown") -> dict:
    """Turn a pre-render subject decision into one immutable placement."""
    placement_zone = str(placement_zone or "").strip().lower()
    if placement_zone not in PLACEMENT_ZONES:
        raise TeacherStickerError(f"未知老师介绍贴片候选位：{placement_zone}")
    side, vertical_band = placement_zone.split("-", 1)
    anchor = f"{side}-middle"
    face_band = str(face_band or "unknown").strip().lower()
    if face_band == "lower":
        raise TeacherStickerError(
            "面部位于画面下部时没有安全贴片布局，请设置 disabled=true")
    if face_band not in FACE_BANDS:
        raise TeacherStickerError(f"未知人物面部纵向区域：{face_band}")
    short_edge = min(canvas_width, canvas_height)
    safe_top = round(canvas_height * 0.40)
    normal_safe_bottom = round(canvas_height * 0.69)
    # Lower candidates deliberately extend beyond the normal subtitle band;
    # the paired per-video subtitle preset moves captions below the sticker.
    safe_bottom_ratio = 0.80 if vertical_band == "lower" else 0.69
    safe_bottom = round(canvas_height * safe_bottom_ratio)
    safe_height = normal_safe_bottom - safe_top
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
    top_ratio = (LOWER_ZONE_TOP_RATIO if vertical_band == "lower"
                 else MIDDLE_ZONE_TOP_RATIO)
    y = round(canvas_height * top_ratio)
    vertical_placement = vertical_band
    # Keep clear of the title block above and the normal subtitle band below.
    y = max(safe_top, y)
    y = min(y, safe_bottom - sticker_height)
    if (x < 0 or y < 0 or x + sticker_width > canvas_width
            or y + sticker_height > canvas_height):
        raise TeacherStickerError("老师介绍贴片固定位置越出画布")
    placement = {
        "placementMode": "per-clip-static", "positionChanges": 0,
        "x": x, "y": y, "width": sticker_width, "height": sticker_height,
        "anchor": anchor,
        "placementZone": placement_zone,
        "faceBand": face_band, "verticalPlacement": vertical_placement,
        "widthRatioOfShortEdge": round(sticker_width / short_edge, 4),
    }
    return placement


def subtitle_margin_for_band(canvas_height: int, subtitle_band: str) -> int:
    """Compile an independently reviewed, per-video fixed subtitle band."""
    subtitle_band = str(subtitle_band or "").strip().lower()
    if subtitle_band not in SUBTITLE_BANDS:
        raise TeacherStickerError(
            f"未知字幕固定带：{subtitle_band or '空'}")
    return round(canvas_height * SUBTITLE_MARGIN_RATIOS[subtitle_band])


def validate_sticker_subtitle_pair(placement: dict, canvas_width: int,
                                   canvas_height: int,
                                   subtitle_band: str) -> None:
    """Require the full-width subtitle safety line to sit below the sticker."""
    margin_v = subtitle_margin_for_band(canvas_height, subtitle_band)
    line_height = round(min(canvas_width, canvas_height) * 110 / 1080)
    subtitle_bottom = canvas_height - margin_v
    subtitle_top = subtitle_bottom - line_height
    sticker_top = int(placement["y"])
    sticker_bottom = sticker_top + int(placement["height"])
    if max(sticker_top, subtitle_top) < min(sticker_bottom, subtitle_bottom):
        raise TeacherStickerError(
            "所选贴片与字幕纵向安全带相交；请为本视频重新选择其中一个位置")
    if subtitle_top < sticker_bottom:
        raise TeacherStickerError(
            "字幕安全带必须完整位于贴片下方；若本视频没有合法贴片位，请设置 disabled=true，字幕必须保留")


def compatible_subtitle_bands(placement: dict, canvas_width: int,
                              canvas_height: int) -> list[str]:
    """Return independently selectable bands that remain below this sticker."""
    compatible = []
    for band in sorted(SUBTITLE_BANDS):
        try:
            validate_sticker_subtitle_pair(
                placement, canvas_width, canvas_height, band)
        except TeacherStickerError:
            continue
        compatible.append(band)
    return compatible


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
    # The camera is normally fixed. Three points are sufficient visual evidence;
    # the enforcement comes from binding every decision to this video's hashes.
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
    profile = profile_from_manifest(manifest)
    stickers_enabled = bool(profile.get("teacherStickerEnabled"))
    if manifest.get("stage") != "layout_ready":
        raise TeacherStickerError(
            f"批次 {batch_id} 当前 stage={manifest.get('stage')}，"
            "老师介绍贴片只允许在 layout_ready 规划")
    directory, plan, plan_fp, default_source = _layout_inputs(batch_id, manifest)
    previous = _existing_proposals(directory, batch_id, plan_fp)
    task_items, proposal_items = [], []
    geometry_cache: dict[Path, dict] = {}
    frame_root = directory / FRAME_DIR
    for item in plan:
        index = int(item["index"])
        accounts = list(item.get("account") or [])
        if len(accounts) != 1 or accounts[0] not in profile.get("accounts", []):
            raise TeacherStickerError(
                f"D{index} 适用账号与 {profile['name']} 配置不一致")
        source = _item_source(item, default_source)
        if source not in geometry_cache:
            geometry_cache[source] = _video_geometry(source)
        geometry = geometry_cache[source]
        start_ms, end_ms = _clip_range_ms(item, directory)
        frames = []
        for number, at_ms in enumerate(_sample_times(start_ms, end_ms), 1):
            frame_path = frame_root / f"D{index}" / f"frame-{number}.jpg"
            _extract_frame(source, at_ms, frame_path)
            frames.append({
                "timeMs": at_ms, "path": str(frame_path.resolve()),
                "sha256": _file_sha256(frame_path),
            })
        subtitle_candidates = [
            {"subtitleBand": band,
             "subtitleMarginV": subtitle_margin_for_band(
                 int(geometry["canvasHeight"]), band)}
            for band in sorted(SUBTITLE_BANDS)
        ]
        if not stickers_enabled:
            evidence_fingerprint = _fingerprint({
                "batchId": batch_id, "index": index, "account": accounts[0],
                "sourceIdentity": _source_identity(manifest, source),
                "clipRangeMs": [start_ms, end_ms],
                "frames": [{"timeMs": frame["timeMs"], "sha256": frame["sha256"]}
                           for frame in frames],
                "subtitleCandidates": subtitle_candidates,
                "disabledByPolicy": True,
            })
            task_items.append({
                "index": index, "title": str(item.get("title") or ""),
                "account": accounts[0], "assetId": "disabled-by-ip-policy",
                "frameEvidence": frames, "disabledByPolicy": True,
                "evidenceFingerprint": evidence_fingerprint,
                "canvasWidth": int(geometry["canvasWidth"]),
                "canvasHeight": int(geometry["canvasHeight"]),
                "candidatePlacements": [],
                "subtitleCandidates": subtitle_candidates,
            })
            proposal_items.append({
                "index": index, "evidenceFingerprint": evidence_fingerprint,
                "disabled": True,
                "subjectPosition": "", "faceBand": "", "faceClearance": "",
                "placementZone": "",
                "subtitleBand": "", "subtitleFaceClearance": "",
                "confidence": "", "reason": "",
            })
            continue
        asset = resolve_account_asset(item.get("account"))
        candidate_placements = []
        for zone in sorted(PLACEMENT_ZONES):
            placement = choose_static_placement(
                asset, int(geometry["canvasWidth"]),
                int(geometry["canvasHeight"]), zone)
            compatible_bands = compatible_subtitle_bands(
                placement, int(geometry["canvasWidth"]),
                int(geometry["canvasHeight"]))
            if compatible_bands:
                candidate_placements.append({
                    **placement, "compatibleSubtitleBands": compatible_bands,
                })
        evidence_fingerprint = _fingerprint({
            "batchId": batch_id,
            "index": index,
            "sourceIdentity": _source_identity(manifest, source),
            "clipRangeMs": [start_ms, end_ms],
            "frames": [{"timeMs": frame["timeMs"], "sha256": frame["sha256"]}
                       for frame in frames],
            "candidatePlacements": candidate_placements,
            "subtitleCandidates": subtitle_candidates,
        })
        task_items.append({
            "index": index, "title": str(item.get("title") or ""),
            "account": asset["account"], "assetId": asset["assetId"],
            "frameEvidence": frames,
            "evidenceFingerprint": evidence_fingerprint,
            "canvasWidth": int(geometry["canvasWidth"]),
            "canvasHeight": int(geometry["canvasHeight"]),
            "candidatePlacements": candidate_placements,
            "subtitleCandidates": subtitle_candidates,
        })
        old = previous.get(index) or {}
        proposal_items.append({
            "index": index,
            "evidenceFingerprint": evidence_fingerprint,
            "disabled": old.get("disabled") is True,
            "subjectPosition": str(old.get("subjectPosition") or ""),
            "faceBand": str(old.get("faceBand") or ""),
            "faceClearance": str(old.get("faceClearance") or ""),
            "placementZone": str(old.get("placementZone") or ""),
            "subtitleBand": str(old.get("subtitleBand") or ""),
            "subtitleFaceClearance": str(
                old.get("subtitleFaceClearance") or ""),
            "confidence": str(old.get("confidence") or ""),
            "reason": str(old.get("reason") or ""),
        })
    task = {
        "version": 8, "batchId": batch_id,
        "renderLayoutPlanFingerprint": plan_fp,
        "policyVersion": POLICY_VERSION,
        "instructions": {
            "ip": {"id": profile["id"], "name": profile["name"]},
            "enabled": stickers_enabled,
            "primarySubject": "以主讲人物的脸和上半身中心为准，综合本视频三张代表帧判断典型位置",
            "left": "主讲人物典型中心位于画面左侧三分之一",
            "center": "主讲人物典型中心位于画面中间三分之一；不明确时也选 center",
            "right": "主讲人物典型中心位于画面右侧三分之一",
            "faceBand": (
                "面部中心在上三分之一填 upper、在中三分之一填 middle；"
                "若位于下三分之一则设置 disabled=true，不得把贴片放到脸上方，也不得填写坐标"
            ),
            "faceClearance": (
                "仅当本条视频三张代表帧中脸部轮廓与所选候选位完全分离，且最窄处仍有至少画面高度5%的"
                "明显背景空隙时填写 clear；任何一帧遮挡、相切、贴边或无法确认都必须 disabled=true"
            ),
            "placement": (
                "逐条从本任务实际给出的 candidatePlacements 中选择 placementZone；"
                "人物偏左只能选右，人物偏右只能选左，人物居中按本视频真实空位选择任一侧。"
                "任务只展示至少存在一个合法字幕下方空间的贴片候选；账号只选素材，绝不继承位置"
            ),
            "subtitle": (
                "同一视频另行选择 subtitleBand=standard|raised|high，并确认 subtitleFaceClearance=clear；"
                "所选档必须在贴片 compatibleSubtitleBands 中，且字幕安全框必须完整位于贴片下方。"
                "三档距画面底部分别为25%/30%/35%。字幕文字按时间出现，但空间带全片固定"
            ),
            "subtitlePriority": (
                "字幕为必选层，贴片为可降级层；若本视频的人脸与版式没有留下合法贴片位，"
                "必须设置 disabled=true，但仍须独立选择并保留字幕带"
            ),
            "noReuse": "禁止沿用其他老师、其他选题、同机位或同场景视频的 placementZone；每条提案必须携带本视频独有 evidenceFingerprint",
            "immutable": "每条只作一次判断，禁止输出时间段、轨迹或关键帧",
        },
        "items": task_items,
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    proposals = {
        "version": 8, "batchId": batch_id,
        "renderLayoutPlanFingerprint": plan_fp,
        "policyVersion": POLICY_VERSION,
        "items": proposal_items,
    }
    proposals["taskFingerprint"] = _fingerprint(task)
    write_json(directory / TASK_JSON, task)
    write_json(directory / PROPOSALS_JSON, proposals)
    lines = [
        f"# 老师介绍贴片人物位置任务｜{batch_id}", "",
        f"- IP：{profile['name']}",
        "逐条查看本视频三张代表帧，独立判断人物位置并选择一个全片固定候选位。", "",
        "- 人物偏左：`subjectPosition=left`，系统把贴片固定在右侧。",
        "- 人物偏右：`subjectPosition=right`，系统把贴片固定在左侧。",
        "- 人物居中：`subjectPosition=center`，根据本视频真实空位选择左侧或右侧，不设跨视频默认边。",
        "- `faceBand=upper|middle` 只记录本视频人脸证据，不再直接决定贴片纵向位置。",
        "- 本条必须从任务实际给出的候选中独立填写 `placementZone`；未展示的候选没有合法的字幕下方空间，不得使用。",
        "- 另行填写 `subtitleBand=standard|raised|high` 和 `subtitleFaceClearance=clear`；所选档必须列在贴片候选的 `compatibleSubtitleBands` 中。",
        "- 字幕安全框必须完整位于贴片下方，二者不得相交，也不允许字幕在贴片上方。程序不会机械移动任一对象。",
        "- 只有本视频三张代表帧里脸部轮廓与所选候选位完全分离，且最窄处仍有至少画面高度 5% 的明显背景空隙，才填写 `faceClearance=clear`。",
        "- `evidenceFingerprint` 由系统按本视频素材、片段范围、三帧哈希和候选位生成，不得删除、替换或借用其他视频的值。",
        "- 遮挡、相切、刚好卡着下巴、空隙不足或无法确认，一律填写 `disabled: true`，不得勉强启用。",
        "- 面部中心位于下三分之一时没有安全布局，填写 `disabled: true`，禁止把贴片放到脸上方。",
        "- 账号只决定贴图样式和批准尺寸，不参与位置判断；禁止复用其他老师、其他选题、同机位或同场景视频的结论。",
        "- 填写 confidence（high/medium/low）和简短 reason；任何情况下都不要填写坐标。",
        "- 字幕是必选层，贴片是可降级层。没有同时避脸且能让字幕完整处于其下方的贴片位时，必须填写 `disabled: true`；仍须独立填写字幕带和字幕净空。", "",
    ]
    for task_item in task_items:
        lines += [
            f"## D{task_item['index']}｜{task_item['title']}", "",
            f"- 账号：{task_item['account']}",
            f"- 贴图样式：{task_item['assetId']}", "",
        ]
        if task_item.get("disabledByPolicy"):
            lines += ["- 当前 IP 尚未配置专属老师贴片，本条已由策略固定关闭。", ""]
        for number, frame in enumerate(task_item["frameEvidence"], 1):
            frame_link = Path(frame["path"]).as_posix()
            lines += [
                f"代表帧 {number}（{frame['timeMs']}ms）：",
                f"![D{task_item['index']}-frame-{number}](<{frame_link}>)", "",
            ]
    atomic_write(directory / TASK_MD, "\n".join(lines))
    return task


def _validate_proposals(payload: dict, plan: list[dict], *,
                        batch_id: str, plan_fp: str,
                        task_fingerprint: str | None = None,
                        evidence_by_index: dict[int, str] | None = None) -> list[dict]:
    if payload.get("batchId") != batch_id:
        raise TeacherStickerError("贴片位置提案 batchId 不匹配")
    if payload.get("renderLayoutPlanFingerprint") != plan_fp:
        raise TeacherStickerError("贴片位置提案对应的标题计划已经变化")
    if payload.get("policyVersion") != POLICY_VERSION:
        raise TeacherStickerError("贴片位置提案策略版本已过期")
    proposal_version = int(payload.get("version") or 1)
    if proposal_version != 8:
        raise TeacherStickerError("贴片与字幕提案版本已过期，请重新 prepare 后按 v8 逐视频填写")
    if task_fingerprint is not None and payload.get("taskFingerprint") != task_fingerprint:
        raise TeacherStickerError("贴片位置提案没有绑定当前批次的逐视频审核任务")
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
        evidence_fingerprint = str(raw.get("evidenceFingerprint") or "").strip()
        if (len(evidence_fingerprint) != 64
                or any(char not in "0123456789abcdef" for char in evidence_fingerprint.lower())):
            raise TeacherStickerError(f"D{index} 缺少本视频独立审核证据指纹")
        if (evidence_by_index is not None
                and evidence_fingerprint != evidence_by_index.get(index)):
            raise TeacherStickerError(f"D{index} 审核证据来自其他视频或已过期")
        subtitle_band = str(raw.get("subtitleBand") or "").strip().lower()
        if subtitle_band not in SUBTITLE_BANDS:
            raise TeacherStickerError(
                f"D{index} subtitleBand 必须逐视频选择 standard、raised 或 high")
        subtitle_face_clearance = str(
            raw.get("subtitleFaceClearance") or "").strip().lower()
        if subtitle_face_clearance not in FACE_CLEARANCES:
            raise TeacherStickerError(
                f"D{index} subtitleFaceClearance 必须是 clear；字幕碰脸或无法确认时不得渲染")
        if raw.get("disabled") is True:
            result.append({
                "index": index, "evidenceFingerprint": evidence_fingerprint,
                "subtitleBand": subtitle_band,
                "subtitleFaceClearance": subtitle_face_clearance,
                "disabled": True,
            })
            seen.add(index)
            continue
        subject_position = str(raw.get("subjectPosition") or "").strip().lower()
        if subject_position not in SUBJECT_POSITIONS:
            raise TeacherStickerError(
                f"D{index} subjectPosition 必须是 left、center 或 right")
        face_band = str(raw.get("faceBand") or "").strip().lower()
        if face_band == "lower":
            raise TeacherStickerError(
                f"D{index} 面部位于下部时没有安全布局，请设置 disabled=true")
        if face_band not in FACE_BANDS - {"unknown"}:
            raise TeacherStickerError(
                f"D{index} faceBand 必须是 upper 或 middle")
        face_clearance = str(raw.get("faceClearance") or "").strip().lower()
        if face_clearance not in FACE_CLEARANCES:
            raise TeacherStickerError(
                f"D{index} faceClearance 必须是 clear；遮挡、相切、贴边或无法确认时请设置 disabled=true")
        placement_zone = str(raw.get("placementZone") or "").strip().lower()
        if placement_zone not in PLACEMENT_ZONES:
            raise TeacherStickerError(
                f"D{index} placementZone 必须逐视频选择 left-middle、right-middle、left-lower 或 right-lower")
        zone_anchor = "left-middle" if placement_zone.startswith("left-") else "right-middle"
        if zone_anchor not in allowed_anchors_for_subject(subject_position):
            raise TeacherStickerError(f"D{index} placementZone 没有放在人物空侧")
        confidence = str(raw.get("confidence") or "").strip().lower()
        if confidence not in {"high", "medium", "low"}:
            raise TeacherStickerError(
                f"D{index} confidence 必须是 high、medium 或 low")
        reason = str(raw.get("reason") or "").strip()
        if len(reason) < 4:
            raise TeacherStickerError(f"D{index} 缺少人物位置判断理由")
        result.append({
            "index": index, "evidenceFingerprint": evidence_fingerprint,
            "subjectPosition": subject_position,
            "faceBand": face_band,
            "faceClearance": face_clearance,
            "placementZone": placement_zone,
            "subtitleBand": subtitle_band,
            "subtitleFaceClearance": subtitle_face_clearance,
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
        directory, plan, plan_fp, default_source = _layout_inputs(batch_id, manifest)
        task = read_json(directory / TASK_JSON)
        task_fingerprint = _fingerprint(task)
        evidence_by_index = {
            int(item["index"]): str(item["evidenceFingerprint"])
            for item in task.get("items") or []
        }
        expected_by_index = {int(base["index"]): base for base in plan}
        actual_items = payload.get("items") or []
        actual_by_index = {int(item["index"]): item for item in actual_items}
        valid = (
            payload.get("schemaVersion") == SCHEMA_VERSION
            and payload.get("policyVersion") == POLICY_VERSION
            and payload.get("batchId") == batch_id
            and payload.get("renderLayoutPlanFingerprint") == plan_fp
            and payload.get("taskFingerprint") == task_fingerprint
            and set(actual_by_index) == set(expected_by_index)
        )
        if valid:
            for index, base in expected_by_index.items():
                item = actual_by_index[index]
                valid = valid and item.get("evidenceFingerprint") == evidence_by_index.get(index)
                source = _item_source(base, default_source)
                geometry = _video_geometry(source)
                subtitle_band = str(item.get("subtitleBand") or "")
                valid = valid and subtitle_band in SUBTITLE_BANDS
                valid = valid and item.get("subtitleFaceClearance") == "clear"
                valid = valid and item.get("subtitleMarginV") == (
                    subtitle_margin_for_band(
                        int(geometry["canvasHeight"]), subtitle_band))
                if item.get("placementMode") == "disabled":
                    valid = valid and int(item.get("positionChanges", -1)) == 0
                    continue
                asset = resolve_account_asset(base.get("account"))
                expected = {
                    "account": asset["account"], "assetId": asset["assetId"],
                    "assetSha256": asset["assetSha256"],
                    "sourceIdentity": _source_identity(manifest, source),
                }
                subject = str(item.get("subjectPosition") or "")
                face_band = str(item.get("faceBand") or "")
                placement_zone = str(item.get("placementZone") or "")
                valid = valid and all(item.get(key) == value
                                      for key, value in expected.items())
                valid = valid and subject in SUBJECT_POSITIONS
                valid = valid and face_band in FACE_BANDS
                valid = valid and placement_zone in PLACEMENT_ZONES
                valid = valid and item.get("anchor") in allowed_anchors_for_subject(subject)
                valid = valid and item.get("placementMode") == "per-clip-static"
                valid = valid and int(item.get("positionChanges", -1)) == 0
                placement = choose_static_placement(
                    asset, int(geometry["canvasWidth"]),
                    int(geometry["canvasHeight"]), placement_zone, face_band)
                validate_sticker_subtitle_pair(
                    placement, int(geometry["canvasWidth"]),
                    int(geometry["canvasHeight"]), subtitle_band)
                valid = valid and all(item.get(key) == value
                                      for key, value in placement.items())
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
    task = read_json(directory / TASK_JSON)
    decisions = _validate_proposals(
        read_json(proposal_path), plan, batch_id=batch_id, plan_fp=plan_fp,
        task_fingerprint=_fingerprint(task),
        evidence_by_index={
            int(item["index"]): str(item["evidenceFingerprint"])
            for item in task.get("items") or []
        })
    decisions_by_index = {item["index"]: item for item in decisions}
    geometry_cache: dict[Path, dict] = {}
    items = []
    for base in plan:
        index = int(base["index"])
        decision = decisions_by_index[index]
        source = _item_source(base, default_source)
        if source not in geometry_cache:
            geometry_cache[source] = _video_geometry(source)
        geometry = geometry_cache[source]
        subtitle_margin_v = subtitle_margin_for_band(
            int(geometry["canvasHeight"]), decision["subtitleBand"])
        if decision.get("disabled") is True:
            items.append({
                "index": index, "recordId": str(base.get("recordId") or ""),
                "evidenceFingerprint": decision["evidenceFingerprint"],
                "subtitleBand": decision["subtitleBand"],
                "subtitleFaceClearance": decision["subtitleFaceClearance"],
                "subtitleMarginV": subtitle_margin_v,
                "placementMode": "disabled", "positionChanges": 0,
                "sourceIdentity": _source_identity(manifest, source),
                "canvasWidth": int(geometry["canvasWidth"]),
                "canvasHeight": int(geometry["canvasHeight"]),
            })
            continue
        asset = resolve_account_asset(base.get("account"))
        placement = choose_static_placement(
            asset, int(geometry["canvasWidth"]),
            int(geometry["canvasHeight"]), decision["placementZone"],
            decision["faceBand"])
        validate_sticker_subtitle_pair(
            placement, int(geometry["canvasWidth"]),
            int(geometry["canvasHeight"]), decision["subtitleBand"])
        items.append({
            "index": index, "recordId": str(base.get("recordId") or ""),
            **asset, **decision, **placement,
            "subtitleMarginV": subtitle_margin_v,
            "sourceIdentity": _source_identity(manifest, source),
            "canvasWidth": int(geometry["canvasWidth"]),
            "canvasHeight": int(geometry["canvasHeight"]),
        })
    payload = {
        "schemaVersion": SCHEMA_VERSION, "policyVersion": POLICY_VERSION,
        "batchId": batch_id, "renderLayoutPlanFingerprint": plan_fp,
        "taskFingerprint": _fingerprint(task),
        "items": items,
        "summary": {
            "items": len(items),
            "business": sum(item.get("assetId") == "business" for item in items),
            "astrology": sum(item.get("assetId") == "astrology" for item in items),
            "stickerLeft": sum(item.get("anchor") == "left-middle" for item in items),
            "stickerRight": sum(item.get("anchor") == "right-middle" for item in items),
            "faceAvoidedBelow": sum(
                item.get("verticalPlacement") == "lower" for item in items),
            "subtitleStandard": sum(
                item.get("subtitleBand") == "standard" for item in items),
            "subtitleRaised": sum(
                item.get("subtitleBand") == "raised" for item in items),
            "subtitleHigh": sum(
                item.get("subtitleBand") == "high" for item in items),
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
        "teacherStickerTaskFingerprint": _fingerprint(task),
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
