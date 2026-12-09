#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Choose one independently reviewed, immutable sticker placement per clip.

The account selects only the visual asset and approved base size. Representative
frames from the current video are reviewed against fixed candidate zones; one
sticker zone and one independent subtitle band are selected before rendering. No decision
is inherited from another video, and no runtime tracking or keyframes exist.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import struct
import subprocess
import time
from pathlib import Path

from .config import FFMPEG_BIN, FFPROBE_BIN, ROOT, ensure_utf8_stdout
from .core.job import job_dir, read_manifest, update_manifest
from .core.utils import atomic_write, read_json, write_json
from .ip_profiles import profile_from_manifest


LAYOUT_POLICY = read_json(ROOT / "config/teacher-sticker-layout.json")
SCHEMA_VERSION = 10
POLICY_VERSION = LAYOUT_POLICY["policyVersion"]
EXPLICIT_REQUIRED_VISUAL_POLICY = POLICY_VERSION
PROPOSAL_VERSION = 10
STICKER_SCALE_PERCENTS = tuple(LAYOUT_POLICY["scalePercents"])
ARTIFACT_NAME = "teacher-sticker-layout.json"
TASK_JSON = "teacher-sticker-task.json"
TASK_MD = "teacher-sticker-scale-task.md"
PROPOSALS_JSON = "teacher-sticker-proposals.json"
FRAME_DIR = "teacher-sticker-frames"
SUBJECT_POSITIONS = {"left", "center", "right"}
FACE_BANDS = {"upper", "middle", "lower", "unknown"}
FACE_CLEARANCES = {"clear"}
PLACEMENT_ZONES = {
    *LAYOUT_POLICY["placementOrder"],
    "left-nearchin", "right-nearchin",
}
SUBTITLE_MARGIN_RATIOS = LAYOUT_POLICY["subtitleMarginRatios"]
SUBTITLE_BANDS = set(SUBTITLE_MARGIN_RATIOS)
SUBTITLE_BAND_ORDER = tuple(SUBTITLE_MARGIN_RATIOS)

# Each video independently selects one fixed, coordinate-free candidate zone.
# Teacher/account chooses artwork and size only; it never chooses position.
MINIMUM_FACE_GAP_RATIO = LAYOUT_POLICY["minimumFaceGapRatio"]


def minimum_face_gap_pixels(canvas_height: int, ratio: float = MINIMUM_FACE_GAP_RATIO) -> int:
    """Shared clearance threshold on the delivery canvas."""
    return math.ceil(canvas_height * ratio)


def policy_for_manifest(manifest: dict) -> str:
    return POLICY_VERSION


def validate_subtitle_adjustment(band: str, review: object) -> dict | None:
    """Lower captions only with a reason and an unchanged static preview."""
    if band != "lowered":
        return None
    if (not isinstance(review, dict) or review.get("originalPositionRejected") is not True
            or len(str(review.get("reason") or "").strip()) < 4):
        raise TeacherStickerError("字幕尽量不下移；例外须说明原位不可用原因并提供静态预览证据")
    path = Path(str(review.get("previewPath") or ""))
    expected = review.get("previewSha256")
    if not path.is_file() or not isinstance(expected, str) or _file_sha256(path) != expected:
        raise TeacherStickerError("字幕下移例外的静态预览缺失或指纹已变，请重新预检")
    return {**review, "previewPath": str(path.resolve())}


def approved_position_shift(manifest: dict) -> int:
    """Read the one batch-bound 58px layout adjustment approved from preview."""
    review = manifest.get("titleSizeReview") or {}
    shift = review.get("stickerShiftDownPx", 0)
    if shift == 0:
        return 0
    if (type(shift) is not int or shift != 58
            or review.get("version") not in {
                "title-size-preview-v1", "title-hierarchy-preview-v1"}
            or review.get("scale") != 0.8
            or review.get("selectedVersion") != "approved-up50"
            or review.get("titleMarginV") != 77
            or review.get("subtitleMarginV") != 422
            or review.get("subtitleBand") != "lowered"):
        raise TeacherStickerError("贴片下移只允许使用本批已确认预览的58px位置")
    path = Path(str(review.get("previewPath") or ""))
    if (not path.is_file()
            or _file_sha256(path) != review.get("previewSha256")):
        raise TeacherStickerError("贴片下移预览缺失或SHA不匹配")
    return shift

# The account decides the artwork and approved display size only.
# Horizontal placement is deliberately absent from this mapping.
UNIVERSAL_ASSET_PATH = "assets/teacher-stickers/universal-8c656b732d76fa54.png"
UNIVERSAL_ASSET_SHA256 = "8c656b732d76fa5441248ee3a1662f11425e7ccd467d0ded88f4f56b6e45d6ed"
ASSET_BY_ACCOUNT = {
    "商学院商业号": {
        "assetId": "business", "rootRelativePath": (
            UNIVERSAL_ASSET_PATH
        ),
        "widthRatio": LAYOUT_POLICY["widthRatios"]["business"],
    },
    "研究院星座号": {
        "assetId": "astrology", "rootRelativePath": (
            UNIVERSAL_ASSET_PATH
        ),
        "widthRatio": LAYOUT_POLICY["widthRatios"]["astrology"],
    },
    "塔罗卡牌号": {
        "assetId": "honglian", "rootRelativePath": (
            "assets/teacher-stickers/honglian.png"
        ),
        "widthRatio": LAYOUT_POLICY["widthRatios"]["honglian"],
    },
    "四柱八字号": {
        "assetId": "feiyi", "rootRelativePath": (
            "素材/菲一老师素材/贴片素材/5473496474347e2a466ab9d8ab54e56a.png"
        ),
        "widthRatio": LAYOUT_POLICY["widthRatios"]["feiyi"],
    },
}


class TeacherStickerError(RuntimeError):
    """The account, visual evidence, proposal, or fixed layout is invalid."""


class StickerDisableAuthorizationRequired(TeacherStickerError):
    def __init__(self, request):
        self.request = request
        super().__init__(f"D{request['scope']['index']}不能输出无贴片视频：须先请求用户明确授权，当前未获授权；请求{request['requestId']}")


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


def _task_asset(accounts: object, manifest: dict) -> dict:
    asset = resolve_account_asset(accounts)
    binding = manifest.get("renderTask") or {}
    scale = binding.get("teacherStickerScale", 1)
    if type(scale) not in (int, float) or scale != 1:
        raise TeacherStickerError("贴片尺寸基准须为1；避脸缩放须从本条布局候选中审核选择")
    override = binding.get('teacherStickerAsset')
    if override is not None:
        if (not isinstance(override, dict) or not override.get('userInstruction')
                or override.get('ipTeacher') != profile_from_manifest(manifest)['name']
                or set(override.get('recordIds') or []) != set(binding.get('recordIds') or [binding.get('recordId')])
                or not override.get('recordIds')):
            raise TeacherStickerError('本次贴片替换须绑定明确用户指令、当前IP和准确制作记录集合')
        path = (ROOT / str(override.get('assetPath') or '')).resolve()
        try:
            path.relative_to((ROOT/'assets/teacher-stickers').resolve())
        except ValueError:
            raise TeacherStickerError('任务专用贴片必须位于受控贴片资源目录') from None
        if (path.suffix.lower() != '.png' or not str(override.get('assetId') or '').strip()
                or _file_sha256(path) != override.get('assetSha256')):
            raise TeacherStickerError('任务专用贴片文件或SHA256不一致')
        info = _png_info(path)
        if (info['width'],info['height']) != (override.get('nativeWidth'),override.get('nativeHeight')):
            raise TeacherStickerError('任务专用贴片原尺寸不一致')
        # assetId identifies the account's approved size family at the encoder
        # boundary. A new drawing is a variant, not a new size family.
        asset = {**asset,'variantId':override['assetId'],'assetPath':path.relative_to(ROOT).as_posix(),
            'assetSha256':override['assetSha256'],'nativeWidth':info['width'],'nativeHeight':info['height']}
    return asset


def validate_left_first(placement_zone: str, review: object) -> dict | None:
    """Right is a reviewed face-clearance fallback, never an account default."""
    if not placement_zone.startswith("right-"):
        return None
    if (not isinstance(review, dict)
            or review.get("faceClearance") not in {"blocked", "insufficient-gap", "uncertain"}
            or len(str(review.get("reason") or "").strip()) < 4):
        raise TeacherStickerError("默认靠左；换右侧须填写leftPlacementRejected的遮脸或净空不足证据和原因")
    return dict(review)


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
                            face_band: str = "unknown", *,
                            scale_percent: int = 100,
                            subtitle_band: str = "standard",
                            approved_shift_down_px: int = 0) -> dict:
    """Turn a pre-render subject decision into one immutable placement."""
    if type(scale_percent) is not int or scale_percent not in STICKER_SCALE_PERCENTS:
        raise TeacherStickerError("贴片尺寸须选择100%、90%、80%或70%候选")
    placement_zone = str(placement_zone or "").strip().lower()
    if placement_zone not in PLACEMENT_ZONES:
        raise TeacherStickerError(f"未知老师介绍贴片候选位：{placement_zone}")
    side, vertical_band = placement_zone.split("-", 1)
    anchor = f"{side}-middle"
    face_band = str(face_band or "unknown").strip().lower()
    if face_band not in FACE_BANDS:
        raise TeacherStickerError(f"未知人物面部纵向区域：{face_band}")
    # Compute once on the 1080-short-edge reference canvas, then scale every
    # dimension from that reference. Native-size caps and rounding must not be
    # recalculated on the smaller draft canvas.
    ratio = min(canvas_width, canvas_height) / LAYOUT_POLICY["referenceShortEdge"]
    reference_width, reference_height = canvas_width / ratio, canvas_height / ratio
    pixel = lambda value: math.floor(value + 0.5)
    safe_top = pixel(reference_height * LAYOUT_POLICY["safeTopRatio"])
    safe_bottom = pixel(reference_height * LAYOUT_POLICY["safeBottomRatio"])
    max_width = max(1, (safe_bottom - safe_top) * int(asset["nativeWidth"]) // int(asset["nativeHeight"]))
    original_width = min(int(asset["nativeWidth"]),
                         pixel(LAYOUT_POLICY["referenceShortEdge"] * float(asset["configuredWidthRatio"])), max_width)
    original_height = pixel(original_width * int(asset["nativeHeight"]) / int(asset["nativeWidth"]))
    scale = scale_percent / 100
    sticker_width = pixel(original_width * scale * ratio)
    sticker_height = pixel(original_height * scale * ratio)
    edge_safe = asset.get("assetSha256") in LAYOUT_POLICY["edgeSafeAssetSha256"]
    margin_x = 0 if edge_safe else pixel(reference_width * LAYOUT_POLICY["defaultHorizontalMarginRatio"] * ratio)
    x = margin_x if side == "left" else canvas_width - margin_x - sticker_width
    if subtitle_band not in SUBTITLE_BANDS:
        raise TeacherStickerError(f"未知字幕固定带：{subtitle_band}")
    subtitle_top = (reference_height - pixel(reference_height * SUBTITLE_MARGIN_RATIOS[subtitle_band])
                    - LAYOUT_POLICY["subtitleSafetyLineHeight"])
    # Lower the sticker to the lowest approved safe edge. Keep its bottom fixed
    # as the size shrinks so the top edge moves down and clears the chin.
    reference_y = max(safe_top, min(safe_bottom - original_height,
                                    subtitle_top - original_height))
    y = pixel((reference_y + original_height) * ratio) - sticker_height
    if approved_shift_down_px:
        if type(approved_shift_down_px) is not int or approved_shift_down_px != 58:
            raise TeacherStickerError("贴片位置超出本批预览批准范围")
        y += pixel(approved_shift_down_px * ratio)
        if y + sticker_height > pixel((subtitle_top - 5) * ratio):
            raise TeacherStickerError("贴片下移后未能在字幕上方保留5px安全间距")
    if vertical_band == "nearchin":
        if (scale_percent != 100 or asset['assetId'] != 'feiyi'
                or (canvas_width, canvas_height) != (1080, 1920)):
            raise TeacherStickerError('此近下巴候选仅适用于菲一老师1080P原尺寸贴片')
        x = 12 if side == 'left' else canvas_width - 12 - sticker_width
        y = 1120
    vertical_placement = (vertical_band if vertical_band == "nearchin"
                          else LAYOUT_POLICY["verticalPlacement"])
    short_edge = min(canvas_width, canvas_height)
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
                                   subtitle_band: str, visible_review=None) -> None:
    """Require the full-width subtitle safety line to sit below the sticker."""
    if placement.get("previewApproval"):
        from .sticker_preview_approval import validate
        validate(placement["previewApproval"], placement)
        if (canvas_width, canvas_height, subtitle_band) != (720, 1280, "standard"):
            raise TeacherStickerError("用户确认贴片预览仅适用于720P原位字幕草稿")
        return
    if str(placement.get('placementZone','')).endswith('-nearchin'):
        from .sticker_visible_fit import validate_visible_fit
        validate_visible_fit(placement,canvas_width,canvas_height,subtitle_band,visible_review)
        return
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
            "字幕安全带必须完整位于贴片下方；若本视频没有合法贴片位，须请求用户授权后才可关闭贴片，字幕必须保留")


def compatible_subtitle_bands(placement: dict, canvas_width: int,
                              canvas_height: int) -> list[str]:
    """Return independently selectable bands that remain below this sticker."""
    compatible = []
    for band in SUBTITLE_BAND_ORDER:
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
    if item.get("wholeSourceRange"):
        source_range = item["wholeSourceRange"]
        return source_range["startMs"], source_range["endMs"]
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
            for band in SUBTITLE_BAND_ORDER
            if manifest.get("subtitleLocked") is not True or band == "standard"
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
                "scalePercent": None, "rejectedScalePercents": [],
                "subtitleBand": "", "subtitleFaceClearance": "",
                "confidence": "", "reason": "",
            })
            continue
        asset = _task_asset(item.get("account"), manifest)
        width, height = int(geometry["canvasWidth"]), int(geometry["canvasHeight"])
        candidate_placements = []
        for scale_percent in STICKER_SCALE_PERCENTS:
            for zone in (*LAYOUT_POLICY["placementOrder"], "left-nearchin", "right-nearchin"):
                if zone.endswith("-nearchin") and (scale_percent != 100 or manifest.get("teacherStickerRequired") is not True
                        or manifest.get("subtitleLocked") is not True or asset['assetId'] != 'feiyi'):
                    continue
                placement = choose_static_placement(
                    asset, width, height, zone, scale_percent=scale_percent,
                    subtitle_band=(manifest.get("titleSizeReview") or {}).get("subtitleBand", "standard"),
                    approved_shift_down_px=approved_position_shift(manifest))
                compatible_bands = ['standard'] if zone.endswith('-nearchin') else compatible_subtitle_bands(placement, width, height)
                if manifest.get('subtitleLocked') is True:
                    compatible_bands = [band for band in compatible_bands if band=='standard']
                if compatible_bands:
                    candidate_placements.append({
                        **placement, "scalePercent": scale_percent,
                        "compatibleSubtitleBands": compatible_bands,
                    })
        evidence_fingerprint = _fingerprint({
            "batchId": batch_id,
            "index": index,
            "sourceIdentity": _source_identity(manifest, source),
            "clipRangeMs": [start_ms, end_ms],
            "asset": asset,
            "frames": [{"timeMs": frame["timeMs"], "sha256": frame["sha256"]}
                       for frame in frames],
            "candidatePlacements": candidate_placements,
            "subtitleCandidates": subtitle_candidates,
            "stickerRequired": manifest.get("teacherStickerRequired") is True,
            "subtitleLocked": manifest.get("subtitleLocked") is True,
        })
        task_items.append({
            "index": index, "title": str(item.get("title") or ""),
            "account": asset["account"], "assetId": asset["assetId"],
            "asset": asset,
            "frameEvidence": frames,
            "evidenceFingerprint": evidence_fingerprint,
            "canvasWidth": int(geometry["canvasWidth"]),
            "canvasHeight": int(geometry["canvasHeight"]),
            "minimumFaceGapPixels": minimum_face_gap_pixels(height),
            "candidatePlacements": candidate_placements,
            "subtitleCandidates": subtitle_candidates,
            "stickerRequired": manifest.get("teacherStickerRequired") is True,
            "subtitleLocked": manifest.get("subtitleLocked") is True,
        })
        old = previous.get(index) or {}
        if old.get("evidenceFingerprint") != evidence_fingerprint:
            old = {}
        proposal_items.append({
            "index": index,
            "evidenceFingerprint": evidence_fingerprint,
            "disabled": old.get("disabled") is True,
            "subjectPosition": str(old.get("subjectPosition") or ""),
            "faceBand": str(old.get("faceBand") or ""),
            "faceClearance": str(old.get("faceClearance") or ""),
            "faceGapPixels": old.get("faceGapPixels"),
            "subtitleAdjustment": old.get("subtitleAdjustment"),
            "leftPlacementRejected": old.get("leftPlacementRejected"),
            "placementZone": str(old.get("placementZone") or ""),
            "scalePercent": old.get("scalePercent"),
            "rejectedScalePercents": old.get("rejectedScalePercents", []),
            "subtitleBand": str(old.get("subtitleBand") or ""),
            "subtitleFaceClearance": str(
                old.get("subtitleFaceClearance") or ""),
            "confidence": str(old.get("confidence") or ""),
            "reason": str(old.get("reason") or ""),
        })
    task = {
        "version": PROPOSAL_VERSION, "batchId": batch_id,
        "renderLayoutPlanFingerprint": plan_fp,
        "policyVersion": policy_for_manifest(manifest),
        "minimumFaceGapRatio": MINIMUM_FACE_GAP_RATIO,
        "subtitlePreference": "standard-first; lowering-requires-static-preview",
        "instructions": {
            "ip": {"id": profile["id"], "name": profile["name"]},
            "enabled": stickers_enabled,
            "primarySubject": "以主讲人物的脸和上半身中心为准，综合本视频三张代表帧判断典型位置",
            "left": "主讲人物典型中心位于画面左侧三分之一",
            "center": "主讲人物典型中心位于画面中间三分之一；不明确时也选 center",
            "right": "主讲人物典型中心位于画面右侧三分之一",
            "faceBand": (
                "面部中心在上三分之一填 upper、在中三分之一填 middle；"
                "面部区域只作证据记录，不直接限制贴片侧或触发关闭"
            ),
            "faceClearance": (
                "仅当本条视频三张代表帧中脸部轮廓与所选候选位完全分离，且最窄处仍有至少画面高度3%的"
                "明显背景空隙时填写clear，并填写抽帧最小保守净空faceGapPixels；任一帧遮挡或无法确认则排除该候选"
            ),
            "placement": (
                "逐条从 candidatePlacements 中选择 placementZone 和 scalePercent；"
                "按100%、90%、80%、70%逐档检查，每档默认左侧；该档左侧遮脸或净空不足才换右侧，并填写leftPlacementRejected。人物左右位置不限制候选侧。"
                "任务只展示至少存在一个合法字幕下方空间的贴片候选；账号只选素材，绝不继承位置"
            ),
            "scaleFallback": (
                "依次检查100%、90%、80%、70%，每档先左后右；该档两侧均失败再缩小一档，选择最大的安全尺寸。"
                "缩小保持底边和靠侧位置，贴片仍完整位于字幕上方；不得因缩小放宽3%画高净空。"
                "rejectedScalePercents填写所有已排除的更大档，例如80%填[100,90]；全失败填[100,90,80,70]。"
                "全部候选失败时disabled=true仅表示申请关闭，须先取得本条用户明确授权，未授权不得编译无贴片视频。"
                "账号配置disabledByPolicy也不能代替用户授权，任何关闭都需要本轮授权。"
            ),
            "subtitle": (
                "字幕优先standard原位；必要时才用lowered底距22%例外，并确认subtitleFaceClearance=clear；"
                "所选档必须在贴片 compatibleSubtitleBands 中，且字幕安全框必须完整位于贴片下方。"
                "尽量不下移。下移必须填写subtitleAdjustment原位失败原因和真实ASS静态预览路径/SHA；subtitleLocked任务仍不得移动字幕。字幕空间带全片固定"
            ),
            "subtitlePriority": (
                "字幕为必选层；没有合法贴片位时停止本条并请求关闭贴片授权，"
                "不能自动降级为无贴片视频。申请须写明recordId、原因及尝试过的各档左右位置；用户明确同意后才可记录授权并继续"
            ),
            "noReuse": "禁止沿用其他老师、其他选题、同机位或同场景视频的 placementZone；每条提案必须携带本视频独有 evidenceFingerprint",
            "immutable": "每条只作一次判断，禁止输出时间段、轨迹或关键帧",
        },
        "items": task_items,
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    proposals = {
        "version": PROPOSAL_VERSION, "batchId": batch_id,
        "renderLayoutPlanFingerprint": plan_fp,
        "policyVersion": policy_for_manifest(manifest),
        "items": proposal_items,
    }
    proposals["taskFingerprint"] = _fingerprint(task)
    write_json(directory / TASK_JSON, task)
    write_json(directory / PROPOSALS_JSON, proposals)
    lines = [
        f"# 老师介绍贴片人物位置任务｜{batch_id}", "",
        f"- IP：{profile['name']}",
        "逐条查看本视频三张代表帧，独立判断人物位置并选择一个全片固定候选位。", "",
        "- 正式版和草稿版共用config/teacher-sticker-layout.json；默认靠左，左侧遮脸或净空不足才换右侧。贴片底边放到安全区允许的最低位置，不能停在画面中部。",
        "- subjectPosition只记录人物位置，不限制贴片侧；换右侧必须填写leftPlacementRejected={faceClearance:blocked|insufficient-gap|uncertain,reason:具体抽帧原因}。",
        "- 新通用PNG自带文字四周安全留白，左侧x=0，右侧x=画宽-贴片宽，不额外加边距。其他老师素材保留各自安全边距。",
        "- faceBand=upper|middle|lower只记录本视频人脸证据，是否安全按实际抽帧净空判断。",
        "- 按100%→90%→80%→70%逐档检查，每档先左后右；该档两侧均失败才缩小，选择最大的安全尺寸。所有尺寸均贴安全区下沿；缩小固定底边，顶边下移以避开脸部，仍须完整位于字幕上方。填写scalePercent和placementZone。",
        "- rejectedScalePercents列出已排除的更大档：100%填[]，90%填[100]，80%填[100,90]，70%填[100,90,80]。全部候选失败才可提交disabled=true、rejectedScalePercents=[100,90,80,70]和原因申请关闭；未获明确授权不得关闭或渲染。",
        "- 字幕优先standard原位，尽量不下移。必要时用lowered（22%底距）须说明原位失败原因并提供真实ASS静态预览路径及SHA；subtitleLocked任务不得调整字幕。所选档必须兼容贴片。",
        "- 字幕安全框必须完整位于贴片下方，二者不得相交，也不允许字幕在贴片上方。程序不会机械移动任一对象。",
        "- 只有本视频三张代表帧里脸部轮廓与所选候选位完全分离，且最窄处仍有至少画面高度 3% 的明显背景空隙，才填写 `faceClearance=clear`。",
        "- `evidenceFingerprint` 由系统按本视频素材、片段范围、三帧哈希和候选位生成，不得删除、替换或借用其他视频的值。",
        "- 填写所有抽帧中下巴到贴片可见边缘的最小保守距离faceGapPixels，至少ceil(画高×3%)；遮挡、空隙不足或无法确认时检查同档另一侧，再尝试下一尺寸档。缩小不能降低净空门槛。",
        "- 70%两侧也无法满足净空才请求关闭授权，不得自行省略贴片。",
        "- 账号决定贴图样式和100%尺寸基准；位置与缩放按本视频代表帧逐档审核，全片固定。",
        "- 填写 confidence（high/medium/low）和简短 reason；任何情况下都不要填写坐标。",
        "- 任何关闭贴片必须先取得本条用户明确同意。申请本身不是同意，Agent不得自行授权；授权绑定批次、记录、本轮任务及证据，输入变化后需重新申请。字幕继续独立保留。", "",
    ]
    for task_item in task_items:
        lines += [
            f"## D{task_item['index']}｜{task_item['title']}", "",
            f"- 账号：{task_item['account']}",
            f"- 贴图样式：{task_item['assetId']}", "",
        ]
        if task_item.get("disabledByPolicy"):
            lines += ["- 当前账号配置未启用贴片；这不是用户关闭授权。须先请求用户同意，不得自动输出无贴片视频。", ""]
        elif task_item["candidatePlacements"]:
            lines += [
                f"画布 {task_item['canvasWidth']} × {task_item['canvasHeight']}，坐标从左上角计。", "",
                "| 尺寸档 | 位置 | x, y | 宽 × 高 | 可用字幕带 |",
                "| --- | --- | --- | --- | --- |",
            ]
            for candidate in task_item["candidatePlacements"]:
                bands = ", ".join(candidate["compatibleSubtitleBands"])
                lines.append(
                    f"| {candidate['scalePercent']}% | {candidate['placementZone']} | "
                    f"{candidate['x']}, {candidate['y']} | "
                    f"{candidate['width']} × {candidate['height']} | {bands} |")
            lines.append("")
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
                        task_items_by_index: dict[int, dict] | None = None,
                        subtitle_bands=None, visual_policy=None,
                        disable_authorization_dir=None, disable_task_file=TASK_JSON,
                        persist_disable_request=False) -> list[dict]:
    if payload.get("batchId") != batch_id:
        raise TeacherStickerError("贴片位置提案 batchId 不匹配")
    if payload.get("renderLayoutPlanFingerprint") != plan_fp:
        raise TeacherStickerError("贴片位置提案对应的标题计划已经变化")
    if payload.get("policyVersion") != (visual_policy or POLICY_VERSION):
        raise TeacherStickerError("贴片位置提案策略版本已过期")
    proposal_version = int(payload.get("version") or 1)
    if proposal_version != PROPOSAL_VERSION:
        raise TeacherStickerError("贴片与字幕提案版本已过期，请重新 prepare 后填写")
    if task_fingerprint is not None and payload.get("taskFingerprint") != task_fingerprint:
        raise TeacherStickerError("贴片位置提案没有绑定当前批次的逐视频审核任务")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise TeacherStickerError("贴片位置提案 items 必须是数组")
    plans_by_index = {int(item["index"]): item for item in plan}
    expected = set(plans_by_index)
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
        task_item = (task_items_by_index or {}).get(index)
        if (task_items_by_index is not None and (task_item is None
                or evidence_fingerprint != task_item.get("evidenceFingerprint"))):
            raise TeacherStickerError(f"D{index} 审核证据来自其他视频或已过期")
        subtitle_band = str(raw.get("subtitleBand") or "").strip().lower()
        if task_item and task_item.get('subtitleLocked') is True and subtitle_band!='standard':
            raise TeacherStickerError('本次明确要求字幕原位，不允许下移字幕')
        if subtitle_band not in (SUBTITLE_BANDS if subtitle_bands is None else subtitle_bands):
            raise TeacherStickerError(
                f"D{index} subtitleBand 必须选择 standard 或有预检证据的 lowered")
        subtitle_face_clearance = str(
            raw.get("subtitleFaceClearance") or "").strip().lower()
        if subtitle_face_clearance not in FACE_CLEARANCES:
            raise TeacherStickerError(
                f"D{index} subtitleFaceClearance 必须是 clear；字幕碰脸或无法确认时不得渲染")
        subtitle_adjustment = validate_subtitle_adjustment(subtitle_band, raw.get("subtitleAdjustment"))
        disabled = raw.get("disabled") is True
        disabled_by_policy = bool(task_item and task_item.get("disabledByPolicy"))
        if disabled_by_policy and not disabled:
            raise TeacherStickerError(f"D{index} 当前 IP 未启用老师贴片")
        candidates = task_item["candidatePlacements"] if task_item is not None else None
        scales = (list(dict.fromkeys(candidate["scalePercent"] for candidate in candidates))
                  if candidates is not None else list(STICKER_SCALE_PERCENTS))
        rejected_scales = raw.get("rejectedScalePercents", [])
        if not isinstance(rejected_scales, list) or any(type(scale) is not int for scale in rejected_scales):
            raise TeacherStickerError(f"D{index} rejectedScalePercents 必须是整数尺寸档的数组")
        if disabled:
            from .sticker_authorization import make_request, find_approval
            reason = str(raw.get("reason") or "").strip()
            if not disabled_by_policy and (rejected_scales != scales or len(reason) < 4):
                raise TeacherStickerError(
                    f"D{index} 关闭贴片前须核对全部候选尺寸并填写 rejectedScalePercents 和原因")
            if not reason:
                reason = "账号配置未启用贴片，申请本条不放贴片"
            request = make_request(batch_id=batch_id, index=index,
                record_id=str(plans_by_index[index].get("recordId") or (task_item or {}).get("recordId") or ""),
                evidence_fingerprint=evidence_fingerprint,
                task_fingerprint=task_fingerprint or payload.get("taskFingerprint") or plan_fp,
                task_file=disable_task_file, reason=reason,
                frames=(task_item or {}).get("frameEvidence", []))
            authorization = find_approval(disable_authorization_dir, request, persist_request=persist_disable_request)
            if authorization is None:
                raise StickerDisableAuthorizationRequired(request)
            if raw.get("disableAuthorization") is not None and raw["disableAuthorization"] != authorization:
                raise TeacherStickerError(f"D{index}关闭贴片授权凭证与本轮用户授权不一致")
            result.append({
                "index": index, "evidenceFingerprint": evidence_fingerprint,
                "subtitleBand": subtitle_band,
                "subtitleFaceClearance": subtitle_face_clearance,
                "disabled": True,
                "rejectedScalePercents": rejected_scales,
                "reason": reason,
                "disableAuthorization": authorization,
                **({"subtitleAdjustment": subtitle_adjustment} if subtitle_adjustment else {}),
            })
            seen.add(index)
            continue
        subject_position = str(raw.get("subjectPosition") or "").strip().lower()
        if subject_position not in SUBJECT_POSITIONS:
            raise TeacherStickerError(
                f"D{index} subjectPosition 必须是 left、center 或 right")
        face_band = str(raw.get("faceBand") or "").strip().lower()
        if face_band not in FACE_BANDS - {"unknown"}:
            raise TeacherStickerError(
                f"D{index} faceBand 必须是 upper、middle 或 lower")
        face_clearance = str(raw.get("faceClearance") or "").strip().lower()
        brief_authorization = raw.get('briefOcclusionAuthorization')
        if brief_authorization is not None:
            from .sticker_brief_occlusion import validate as validate_brief, CLEARANCE as brief_clearance
            try:
                validate_brief(brief_authorization, directory=disable_authorization_dir,
                    batch_id=batch_id, index=index, record_id=str(plans_by_index[index].get('recordId') or ''),
                    task_fingerprint=task_fingerprint, evidence_fingerprint=evidence_fingerprint, task_item=task_item)
            except (ValueError, TypeError) as error:
                raise TeacherStickerError(str(error)) from error
            if face_clearance != brief_clearance:
                raise TeacherStickerError('短暂遮挡例外不得写成全帧净空通过')
        elif face_clearance not in FACE_CLEARANCES:
            raise TeacherStickerError(
                f"D{index} faceClearance 必须是 clear；遮挡、相切、贴边或无法确认时请检查其他候选")
        placement_zone = str(raw.get("placementZone") or "").strip().lower()
        visible_review = raw.get('visibleFitReview')
        if placement_zone.endswith('-nearchin'):
            if not task_item or task_item.get('subtitleLocked') is not True:
                raise TeacherStickerError('近下巴布局须绑定本视频的原位字幕审核任务')
            from .sticker_visible_fit import validate_visible_fit
            asset = resolve_account_asset(['四柱八字号'])
            placement = choose_static_placement(asset,task_item['canvasWidth'],task_item['canvasHeight'],placement_zone)
            validate_visible_fit(placement,task_item['canvasWidth'],task_item['canvasHeight'],subtitle_band,visible_review,
                text_fingerprint=_fingerprint([x['text'] for x in plans_by_index[index].get('approvedSubtitles',[])]))
        if placement_zone not in PLACEMENT_ZONES:
            raise TeacherStickerError(
                f"D{index} placementZone 必须选择本条任务列出的左侧或右侧候选")
        left_rejected = validate_left_first(placement_zone, raw.get("leftPlacementRejected"))
        scale_percent = raw.get("scalePercent")
        if type(scale_percent) is not int or scale_percent not in scales or scale_percent not in STICKER_SCALE_PERCENTS:
            raise TeacherStickerError(f"D{index} scalePercent 必须选择任务中列出的尺寸档")
        preview_reference = raw.get("previewApproval")
        if preview_reference is not None:
            from .sticker_preview_approval import validate as validate_preview
            candidate = next((c for c in candidates or [] if c.get("candidateId") == raw.get("candidateId")), None)
            if (disable_task_file != "review-draft-sticker-task.json" or not plans_by_index[index].get("reviewDraft")
                    or not candidate or candidate.get("previewApproval") != preview_reference):
                raise TeacherStickerError("贴片预览批准必须来自本条当前草稿候选")
            validate_preview(preview_reference, candidate, plan=plans_by_index[index])
        if rejected_scales != ([] if preview_reference is not None else scales[:scales.index(scale_percent)]):
            raise TeacherStickerError(f"D{index} rejectedScalePercents须按顺序列出两侧均已排除的全部更大尺寸档")
        if candidates is not None and not any(
                candidate["placementZone"] == placement_zone
                and candidate["scalePercent"] == scale_percent
                and subtitle_band in candidate["compatibleSubtitleBands"]
                for candidate in candidates):
            raise TeacherStickerError(f"D{index} 贴片尺寸、位置与字幕带必须是任务中列出的有效组合")
        confidence = str(raw.get("confidence") or "").strip().lower()
        if confidence not in {"high", "medium", "low"}:
            raise TeacherStickerError(
                f"D{index} confidence 必须是 high、medium 或 low")
        reason = str(raw.get("reason") or "").strip()
        if len(reason) < 4:
            raise TeacherStickerError(f"D{index} 缺少人物位置判断理由")
        # This remains a visual review, not an automatic face detector. Require
        # its conservative sampled minimum in delivery-canvas pixels.
        gap_pixels = raw.get("faceGapPixels")
        if task_item and type(task_item.get("canvasHeight")) is int:
            required = minimum_face_gap_pixels(task_item["canvasHeight"])
            if type(gap_pixels) is not int or gap_pixels < required:
                raise TeacherStickerError(f"D{index} faceGapPixels 须填写本条抽帧最小下巴净空，至少3%画高（{required}px）")
        result.append({
            "index": index, "evidenceFingerprint": evidence_fingerprint,
            "subjectPosition": subject_position,
            "faceBand": face_band,
            "faceClearance": face_clearance,
            "placementZone": placement_zone,
            "scalePercent": scale_percent,
            "rejectedScalePercents": rejected_scales,
            "subtitleBand": subtitle_band,
            "subtitleFaceClearance": subtitle_face_clearance,
            "confidence": confidence, "reason": reason,
            **({"previewApproval": preview_reference} if preview_reference is not None else {}),
            **({'visibleFitReview':visible_review} if visible_review else {}),
            "visualPolicyVersion": visual_policy or POLICY_VERSION,
            **({"leftPlacementRejected": left_rejected} if left_rejected else {}),
            **({"faceGapPixels": gap_pixels} if gap_pixels is not None else {}),
            **({'briefOcclusionAuthorization':brief_authorization,
                'faceGapPixelsScope':'non-excepted-sampled-frames'} if brief_authorization is not None else {}),
            **({"subtitleAdjustment": subtitle_adjustment} if subtitle_adjustment else {}),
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
        policy = payload.get("policyVersion")
        supported_policy = policy == policy_for_manifest(manifest)
        task_items_by_index = {
            int(item["index"]): item
            for item in task.get("items") or []
        }
        expected_by_index = {int(base["index"]): base for base in plan}
        actual_items = payload.get("items") or []
        actual_by_index = {int(item["index"]): item for item in actual_items}
        valid = (
            payload.get("schemaVersion") == SCHEMA_VERSION
            and supported_policy
            and task.get("policyVersion") == policy
            and payload.get("batchId") == batch_id
            and payload.get("renderLayoutPlanFingerprint") == plan_fp
            and payload.get("taskFingerprint") == task_fingerprint
            and set(actual_by_index) == set(expected_by_index) == set(task_items_by_index)
        )
        if valid and policy == policy_for_manifest(manifest):
            _validate_proposals({
                "version": PROPOSAL_VERSION,
                "batchId": batch_id,
                "policyVersion": policy,
                "renderLayoutPlanFingerprint": plan_fp,
                "taskFingerprint": task_fingerprint,
                "items": [{**item, "disabled": item.get("placementMode") == "disabled"}
                          for item in actual_items],
            }, plan, batch_id=batch_id, plan_fp=plan_fp, task_items_by_index=task_items_by_index,
                task_fingerprint=task_fingerprint, disable_authorization_dir=directory,
                visual_policy=policy if manifest.get("teacherStickerRequired") is True else None)
        if valid:
            for index, base in expected_by_index.items():
                item = actual_by_index[index]
                valid = valid and item.get("evidenceFingerprint") == task_items_by_index[index]["evidenceFingerprint"]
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
                asset = _task_asset(base.get("account"), manifest)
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
                valid = valid and item.get("placementMode") == "per-clip-static"
                valid = valid and int(item.get("positionChanges", -1)) == 0
                valid = valid and item.get("approvedShiftDownPx", 0) == approved_position_shift(manifest)
                placement = choose_static_placement(
                    asset, int(geometry["canvasWidth"]),
                    int(geometry["canvasHeight"]), placement_zone, face_band,
            scale_percent=item["scalePercent"] if policy == POLICY_VERSION else 100,
                    subtitle_band=subtitle_band,
                    approved_shift_down_px=approved_position_shift(manifest))
                validate_sticker_subtitle_pair(
                    placement, int(geometry["canvasWidth"]),
                    int(geometry["canvasHeight"]), subtitle_band, item.get('visibleFitReview'))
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
    if task.get("policyVersion") != policy_for_manifest(manifest):
        raise TeacherStickerError("贴片审核规则已更新，请重新prepare")
    decisions = _validate_proposals(
        read_json(proposal_path), plan, batch_id=batch_id, plan_fp=plan_fp,
        task_fingerprint=_fingerprint(task),
        task_items_by_index={int(item["index"]): item for item in task["items"]},
        disable_authorization_dir=directory, persist_disable_request=True,
        visual_policy=policy_for_manifest(manifest) if manifest.get("teacherStickerRequired") is True else None)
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
                "rejectedScalePercents": decision["rejectedScalePercents"],
                "reason": decision["reason"],
                "disableAuthorization": decision["disableAuthorization"],
                **({"subtitleAdjustment": decision["subtitleAdjustment"]} if decision.get("subtitleAdjustment") else {}),
                "sourceIdentity": _source_identity(manifest, source),
                "canvasWidth": int(geometry["canvasWidth"]),
                "canvasHeight": int(geometry["canvasHeight"]),
            })
            continue
        asset = _task_asset(base.get("account"), manifest)
        task_item = next(item for item in task["items"] if item["index"] == index)
        if task_item.get("asset") != asset:
            raise TeacherStickerError(f"D{index} 贴片素材已变化，请重新prepare并审核")
        placement = choose_static_placement(
            asset, int(geometry["canvasWidth"]),
            int(geometry["canvasHeight"]), decision["placementZone"],
            decision["faceBand"], scale_percent=decision["scalePercent"],
            subtitle_band=decision["subtitleBand"],
            approved_shift_down_px=approved_position_shift(manifest))
        validate_sticker_subtitle_pair(
            placement, int(geometry["canvasWidth"]),
            int(geometry["canvasHeight"]), decision["subtitleBand"], decision.get('visibleFitReview'))
        items.append({
            "index": index, "recordId": str(base.get("recordId") or ""),
            **asset, **decision, **placement,
            "approvedShiftDownPx": approved_position_shift(manifest),
            "subtitleMarginV": subtitle_margin_v,
            "sourceIdentity": _source_identity(manifest, source),
            "canvasWidth": int(geometry["canvasWidth"]),
            "canvasHeight": int(geometry["canvasHeight"]),
        })
    payload = {
        "schemaVersion": SCHEMA_VERSION, "policyVersion": policy_for_manifest(manifest),
        "batchId": batch_id, "renderLayoutPlanFingerprint": plan_fp,
        "taskFingerprint": _fingerprint(task),
        "items": items,
        "summary": {
            "items": len(items),
            "business": sum(item.get("assetId") == "business" for item in items),
            "astrology": sum(item.get("assetId") == "astrology" for item in items),
            "stickerLeft": sum(item.get("anchor") == "left-middle" for item in items),
            "stickerRight": sum(item.get("anchor") == "right-middle" for item in items),
            "subtitleStandard": sum(
                item.get("subtitleBand") == "standard" for item in items),
            "subtitleLowered": sum(
                item.get("subtitleBand") == "lowered" for item in items),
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
        "teacherStickerPolicyVersion": policy_for_manifest(manifest),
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
    except StickerDisableAuthorizationRequired as error:
        print(json.dumps({"status": "awaiting_user_authorization", **error.request}, ensure_ascii=False))
        print(f"⏸ {error}；保留字幕与现有视频，不关闭贴片、不继续渲染。")
        return 4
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
