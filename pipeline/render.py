#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""录制环节：只消费通过标题布局闸门的人工终稿计划。

强制闸门：
  1. stage 必须是 layout_ready；
  2. 先用 --sample 录制三条差异化样片；
  3. 用户验收后显式执行 --approve-samples；
  4. 默认命令才允许整批录制和发布。
"""
from __future__ import annotations

import argparse
import copy
import glob
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

from . import cut_audio
from .approved_audio import (
    MIN_NO_SPEECH_MS,
    VERIFIED_SPEECH_GUARD_MS,
    resolve_verified_speech_no_speech_ranges,
    verified_speech_islands,
)
from .config import FFPROBE_BIN, NODE_EXE, ROOT, ensure_utf8_stdout
from .core.job import advance_stage, job_dir, read_manifest, update_manifest
from .core.utils import read_json, run_cmd, write_json
from .publish_text_policy import (
    PublishTextPolicyError,
    assert_render_plan_clean,
    load_publish_lexicon,
)
from .title_layout import POLICY_VERSION as TITLE_LAYOUT_POLICY_VERSION
from .title_policy import title_disabled


class RenderGateError(RuntimeError):
    """录制计划或样片闸门不满足。"""


RENDER_POLICY_VERSION = (
    "dbs-compact-single-encode-sub85-v16"
)
HIGHLIGHT_SELECTION_JSON = "highlight-selection.json"
RENDER_RECEIPT_SCHEMA_VERSION = 1
RENDER_RECEIPT_DIR = "workflow-render-receipts"
HUMAN_PREFIX_LEAD_IN_MS = 150


def workflow_full_authorized(manifest: dict, run_id: str) -> bool:
    orchestration = manifest.get("orchestration") or {}
    return bool(run_id and run_id == orchestration.get("runId")
                and orchestration.get("state") == "rendering")


def validate_title_layout_policy(selection: dict, plan: list[dict],
                                 artifacts: dict) -> None:
    """Reject stale layouts so an old all-single plan cannot be re-rendered."""
    if (selection.get("policyVersion") != TITLE_LAYOUT_POLICY_VERSION
            or artifacts.get("titleLayoutPolicyVersion") != TITLE_LAYOUT_POLICY_VERSION):
        raise RenderGateError("标题布局使用旧行数策略，请重新生成标题布局")
    for item in plan:
        required = int(item.get("titleRequiredLineCount") or 0)
        lines = item.get("titleLines") or []
        # Legacy compiled plans can omit the raw title while still carrying a
        # fully validated titleLines layout.  Only an explicit present title
        # may opt out of rendering.
        if "title" in item and title_disabled(item.get("title")):
            if required != 0 or lines:
                raise RenderGateError(
                    f"D{item.get('index')} 已关闭标题但布局仍包含标题行")
            continue
        if required not in {1, 2} or len(lines) != required:
            raise RenderGateError(
                f"D{item.get('index')} 标题行数未通过当前确定性布局策略")


def render_workflow_items(video: str, source: Path, plan: list[dict],
                          out_dir: Path, plan_dir: Path, *,
                          trusted_outputs: dict[int, dict] | None = None,
                          resume_audit: list[dict] | None = None) -> list[dict]:
    """逐条断点续渲；只有凭证和媒体校验均通过的成片才允许复用。"""
    failures = []
    audit = resume_audit if resume_audit is not None else []
    trusted_outputs = trusted_outputs or {}
    plan_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    receipt_dir = plan_dir.parent / RENDER_RECEIPT_DIR
    receipt_dir.mkdir(parents=True, exist_ok=True)
    context = _render_receipt_context(Path(video), Path(source))
    for item in plan:
        index = int(item["index"])
        item_plan = plan_dir / f"D{index}.json"
        write_json(item_plan, [item])
        receipt_path = receipt_dir / f"D{index}.json"
        reusable, reason = _validated_receipt_output(
            receipt_path, out_dir, index, item, context)
        acoustic = "acousticAudit" in (item.get("cleanup") or {})
        if reusable is not None and acoustic:
            if not read_json(receipt_path).get("media", {}).get("cutTiming"):
                reusable, reason = None, "缺少实际气口时间轴"
        if reusable is None and index in trusted_outputs and not acoustic:
            reusable, reason = _adopt_trusted_output(
                receipt_path, out_dir, index, item, context,
                trusted_outputs[index])
        if reusable is not None:
            audit.append({
                "index": index,
                "action": "reused",
                "file": reusable.name,
                "reason": reason,
            })
            print(f"      [续渲] D{index} 复用已有成片：{reusable.name}")
            continue

        temp_dir = None
        try:
            temp_root = out_dir / ".rendering"
            temp_root.mkdir(parents=True, exist_ok=True)
            temp_dir = Path(tempfile.mkdtemp(prefix=f"D{index}-", dir=temp_root))
            render_clip(
                video, str(source), str(item_plan), str(temp_dir),
                log_file=out_dir / "logs" / f"D{index}.log")
            candidate = _rendered_files(temp_dir).get(index)
            if candidate is None:
                raise RuntimeError(f"D{index} 渲染命令成功但临时目录没有成片")
            media = _probe_rendered_output(candidate)
            if acoustic:
                resolved = read_json(temp_dir / "edit-plans.json")[0]
                media["cutTiming"] = cut_audio.output_timing(resolved)
            final_output = out_dir / candidate.name
            os.replace(candidate, final_output)
            _write_render_receipt(
                receipt_path, index, item, context, final_output, media)
            audit.append({
                "index": index,
                "action": "rendered",
                "file": final_output.name,
                "reason": reason,
            })
        except (RuntimeError, OSError) as error:
            failures.append({
                "index": index, "title": item.get("title", ""),
                "error": str(error)[:300],
            })
        finally:
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)
    return failures


MAX_HIGHLIGHT_DURATION_MS = 5000


def _approved_highlight_duration_ms(base: dict, start: int, end: int, *,
                                    source_start_ms: int | None = None,
                                    source_end_ms: int | None = None) -> int:
    """按批准字幕的源时间轴计算高光原始跨度，旧选择也不能绕过5秒闸门。"""
    if source_start_ms is not None or source_end_ms is not None:
        if source_start_ms is None or source_end_ms is None or source_end_ms <= source_start_ms:
            raise RenderGateError(f"D{base.get('index')} 高光精确时间范围无效")
        return source_end_ms - source_start_ms
    rows = {
        int(item["utteranceIndex"]): item
        for item in base.get("approvedSubtitles") or []
    }
    selected = [rows[index] for index in range(start, end + 1) if index in rows]
    if len(selected) != end - start + 1:
        raise RenderGateError(f"D{base.get('index')} 高光缺少批准字幕时间轴")
    return int(selected[-1]["sourceEndMs"]) - int(selected[0]["sourceStartMs"])


def load_highlight_selection(directory: Path, approved_plan: list[dict],
                             approved_plan_fp: str) -> tuple[dict[int, dict | None], str | None]:
    """读取独立高光覆盖层；不修改字幕批准计划和人工终稿指纹。"""
    path = directory / HIGHLIGHT_SELECTION_JSON
    if not path.exists():
        return {}, None
    payload = read_json(path)
    if payload.get("approvedPlanFingerprint") != approved_plan_fp:
        raise RenderGateError("高光选择对应的字幕批准计划已经变化，请重新选择高光")
    plan_by_index = {int(item["index"]): item for item in approved_plan}
    result = {}
    for raw in payload.get("items") or []:
        index = int(raw.get("index", 0))
        if index in result:
            raise RenderGateError(f"高光选择包含重复 D{index}")
        base = plan_by_index.get(index)
        if not base:
            raise RenderGateError(f"高光选择 D{index} 不在字幕批准计划中")
        hook = raw.get("hook")
        if hook is not None:
            try:
                start = int(hook["startUtteranceIndex"])
                end = int(hook["endUtteranceIndex"])
            except (KeyError, TypeError, ValueError):
                raise RenderGateError(f"D{index} 高光 U 范围无效") from None
            if end < start or end - start + 1 > 3:
                raise RenderGateError(f"D{index} 高光只能是连续1~3句")
            approved_indexes = {
                int(item["utteranceIndex"]) for item in base.get("approvedSubtitles") or []
            }
            if not set(range(start, end + 1)).issubset(approved_indexes):
                raise RenderGateError(f"D{index} 高光包含人工终稿已删除的句子")
            source_start_ms = (int(hook["sourceStartMs"])
                               if hook.get("sourceStartMs") is not None else None)
            source_end_ms = (int(hook["sourceEndMs"])
                             if hook.get("sourceEndMs") is not None else None)
            duration_ms = _approved_highlight_duration_ms(
                base, start, end, source_start_ms=source_start_ms,
                source_end_ms=source_end_ms)
            if duration_ms > MAX_HIGHLIGHT_DURATION_MS:
                raise RenderGateError(
                    f"D{index} 高光实际时长 {duration_ms / 1000:.2f} 秒，不能超过5秒")
            hook = {
                "startUtteranceIndex": start,
                "endUtteranceIndex": end,
                "reason": str(hook.get("reason") or raw.get("reason") or "人工终稿后的高光选择"),
                **({"sourceStartMs": source_start_ms, "sourceEndMs": source_end_ms}
                   if source_start_ms is not None else {}),
            }
        result[index] = hook
    return result, _fingerprint(payload)


def _speech_ranges_for_item(item: dict, activity: dict | None) -> list[dict]:
    if not activity:
        return []
    subtitles = item.get("approvedSubtitles") or []
    if not subtitles:
        return []
    result, _ = resolve_verified_speech_no_speech_ranges(
        activity.get("noSpeechRanges") or [], subtitles,
        activity.get("speechSegments") or [])
    return result


def _refine_human_partial_ranges(item: dict, ranges: list[dict],
                                 activity: dict | None) -> list[dict]:
    """Snap prefix deletions into the following low-energy boundary.

    SenseVoice distributes characters approximately inside an utterance. For a
    human deletion such as ``参加，参加...`` the proportional end can land in
    the first take. A following waveform valley is stronger evidence for the
    end of that discarded take. Keep up to ``HUMAN_PREFIX_LEAD_IN_MS`` from the
    quiet tail of the valley so the next body segment starts before the kept
    phoneme: the existing audio fade then runs inside quiet pre-roll instead of
    attenuating the consonant onset. Only prefix deletions carrying the readback
    audit metadata are eligible; all legacy/manual ranges remain byte-for-byte
    stable.
    """
    if not activity:
        return [dict(value) for value in ranges]
    waveform = activity.get("waveformLowEnergyRanges") or []
    audited_partial_ranges = (item.get("approvalAudit") or {}).get(
        "partialRemovalRanges") or []
    subtitles = {
        int(row["utteranceIndex"]): row
        for row in item.get("approvedSubtitles") or []
        if row.get("utteranceIndex") is not None
    }
    refined = []
    for raw in ranges:
        value = dict(raw)
        if value.get("sourceCharRange") is None:
            matching_audit = next((candidate for candidate in audited_partial_ranges
                                   if int(candidate.get("startMs", -1)) == int(value.get("startMs", -2))
                                   and int(candidate.get("endMs", -1)) == int(value.get("endMs", -2))), None)
            if matching_audit:
                value.update({
                    key: matching_audit[key]
                    for key in ("sourceCharRange", "sourceText", "utteranceIndex")
                    if key in matching_audit
                })
        char_range = value.get("sourceCharRange")
        utterance_index = value.get("utteranceIndex")
        is_human = "飞书人工终稿删除句内文字" in str(value.get("reason") or "")
        if (not is_human or not isinstance(char_range, list) or len(char_range) < 2
                or int(char_range[0]) != 0 or utterance_index is None):
            refined.append(value)
            continue
        subtitle = subtitles.get(int(utterance_index))
        if not subtitle:
            refined.append(value)
            continue
        original_end = int(value["endMs"])
        utterance_end = int(subtitle["sourceEndMs"])
        candidates = []
        for low in waveform:
            low_start = int(low["startMs"])
            low_end = int(low["endMs"])
            if low_end <= original_end or low_end > utterance_end:
                continue
            distance = max(0, low_start - original_end)
            if distance <= 600 and low_start >= int(value["startMs"]):
                candidates.append((distance, low_start, low_end, low))
        if candidates:
            _, low_start, low_end, low = min(candidates, key=lambda entry: entry[:3])
            # Never move before the human deletion estimate or the beginning of
            # the verified low-energy valley. Preserve only the quiet tail, up
            # to the configured target, immediately before the kept take.
            proposed_end = max(
                original_end,
                low_start,
                low_end - HUMAN_PREFIX_LEAD_IN_MS,
            )
            explicit_spans = [
                span for span in subtitle.get("sourceSpans") or []
                if int(span["endMs"]) > original_end
            ]
            protected_span = min(
                explicit_spans,
                key=lambda span: (int(span["startMs"]), int(span["endMs"])),
                default=None,
            )
            protected_start = (
                int(protected_span["startMs"]) if protected_span else None
            )
            refined_end = proposed_end
            if protected_start is not None:
                refined_end = min(
                    proposed_end,
                    max(original_end, protected_start),
                )
            preserved_lead_in_ms = min(
                HUMAN_PREFIX_LEAD_IN_MS,
                max(0, low_end - refined_end),
            )
            value["endMs"] = refined_end
            protection_applied = refined_end < proposed_end
            if protection_applied:
                value["reason"] = (
                    f"{value['reason']}；低能量切口扩张越过第一个保留字边界，"
                    f"收口到 {refined_end}ms")
            else:
                value["reason"] = (
                    f"{value['reason']}；前缀删除切口进入后续低能量区并保留"
                    f" {preserved_lead_in_ms}ms 自然前摇，收口到 {refined_end}ms")
            value["boundaryRefinement"] = {
                "kind": (
                    "prefix-low-energy-clamped-by-kept-text"
                    if protection_applied
                    else "prefix-to-following-low-energy-lead-in"
                ),
                "originalEndMs": original_end,
                "waveformStartMs": low_start,
                "waveformEndMs": low_end,
                "proposedEndMs": proposed_end,
                "refinedEndMs": refined_end,
                "targetLeadInMs": HUMAN_PREFIX_LEAD_IN_MS,
                "preservedLeadInMs": preserved_lead_in_ms,
                "bridgedNoiseMs": int(low.get("bridgedNoiseMs", 0)),
                **({
                    "keptTextSourceSpan": {
                        "startMs": int(protected_span["startMs"]),
                        "endMs": int(protected_span["endMs"]),
                    },
                    "protectionApplied": True,
                } if protection_applied else {}),
            }
        refined.append(value)
    return refined


def load_speech_activity(batch_id: str, directory: Path,
                         manifest: dict) -> tuple[dict, str]:
    """Load the mandatory, source-bound VAD audit produced before rendering."""
    from .speech_activity import ARTIFACT_NAME, artifact_fingerprint, artifact_is_current

    if not artifact_is_current(batch_id, manifest):
        raise RenderGateError(
            "缺少当前素材对应的无语音检测产物；请先运行 "
            f"python -m pipeline.speech_activity --job {batch_id}")
    payload = read_json(directory / ARTIFACT_NAME)
    fingerprint = artifact_fingerprint(payload)
    expected = (manifest.get("artifacts") or {}).get("speechActivityFingerprint")
    if fingerprint != expected:
        raise RenderGateError("无语音检测产物指纹不一致，拒绝录制")
    return payload, fingerprint


def load_teacher_sticker_layout(batch_id: str, directory: Path,
                                manifest: dict,
                                plan: list[dict]) -> tuple[dict[int, dict], str]:
    """Load the source/account-bound fixed sticker layout for every clip."""
    from .teacher_sticker import (ARTIFACT_NAME, LAYOUT_POLICY, TeacherStickerError,
                                  validate_left_first,
                                  artifact_fingerprint,
                                  artifact_is_current)

    if not artifact_is_current(batch_id, manifest):
        raise RenderGateError(
            "缺少当前标题计划、账号和贴片素材对应的固定贴片布局；请先运行 "
            f"python -m pipeline.teacher_sticker prepare --job {batch_id}，"
            "完成人物位置提案后再 apply")
    payload = read_json(directory / ARTIFACT_NAME)
    fingerprint = artifact_fingerprint(payload)
    try:
        by_index = {int(item["index"]): item for item in payload.get("items") or []}
        expected_indexes = {int(item["index"]) for item in plan}
    except (KeyError, TypeError, ValueError):
        raise RenderGateError("老师介绍贴片布局包含无效序号") from None
    if set(by_index) != expected_indexes:
        raise RenderGateError("老师介绍贴片布局条目与标题渲染计划不一致")
    for base in plan:
        index = int(base["index"])
        layout = by_index[index]
        evidence_fingerprint = str(layout.get("evidenceFingerprint") or "")
        if (len(evidence_fingerprint) != 64
                or any(char not in "0123456789abcdef"
                       for char in evidence_fingerprint.lower())):
            raise RenderGateError(f"D{index} 缺少本视频独立审核证据指纹")
        subtitle_band = str(layout.get("subtitleBand") or "")
        if subtitle_band not in {"standard", "lowered"}:
            raise RenderGateError(f"D{index} 缺少逐视频字幕固定带")
        if layout.get("subtitleFaceClearance") != "clear":
            raise RenderGateError(f"D{index} 未确认字幕固定带避开本视频人脸")
        if not isinstance(layout.get("subtitleMarginV"), int):
            raise RenderGateError(f"D{index} 字幕固定带缺少编译后的垂直边距")
        if layout.get("placementMode") == "disabled":
            if int(layout.get("positionChanges", -1)) != 0:
                raise RenderGateError(f"D{index} 已关闭老师介绍贴片但包含位置变化")
            from .sticker_authorization import validate_receipt
            try:
                validate_receipt(layout.get("disableAuthorization"), index=index,
                    record_id=str(base.get("recordId") or ""), evidence_fingerprint=evidence_fingerprint)
            except ValueError as error:
                raise RenderGateError(str(error)) from error
            continue
        if layout.get("placementMode") != "per-clip-static":
            raise RenderGateError(f"D{index} 老师介绍贴片不是全程固定布局")
        if int(layout.get("positionChanges", -1)) != 0:
            raise RenderGateError(f"D{index} 老师介绍贴片不能包含位置变化")
        try:
            validate_left_first(str(layout.get("placementZone") or ""), layout.get("leftPlacementRejected"))
        except TeacherStickerError as error:
            raise RenderGateError(str(error)) from error
        placement_zone = str(layout.get("placementZone") or "")
        if placement_zone not in {
                "left-middle", "right-middle",
                "left-nearchin", "right-nearchin"}:
            raise RenderGateError(f"D{index} 缺少逐视频固定候选位")
        zone_anchor = ("left-middle" if placement_zone.startswith("left-")
                       else "right-middle")
        zone_vertical = placement_zone.rsplit("-", 1)[1]
        if layout.get("anchor") != zone_anchor:
            raise RenderGateError(f"D{index} 固定候选位与贴片横向坐标不一致")
        expected_vertical = ("nearchin" if zone_vertical == "nearchin"
                             else LAYOUT_POLICY["verticalPlacement"])
        if layout.get("verticalPlacement") != expected_vertical:
            raise RenderGateError(f"D{index} 固定候选位与贴片纵向坐标不一致")
        face_band = str(layout.get("faceBand") or "")
        if face_band not in {"upper", "middle", "lower", "unknown"}:
            raise RenderGateError(f"D{index} 缺少有效人物面部纵向区域")
        if layout.get("faceClearance") != "clear":
            raise RenderGateError(
                f"D{index} 未确认贴片与脸部保留明显空隙；遮挡、相切或贴边时必须关闭贴片")
        accounts = base.get("account") or []
        if len(accounts) != 1 or layout.get("account") != accounts[0]:
            raise RenderGateError(f"D{index} 老师介绍贴片与适用账号不匹配")
    return by_index, fingerprint


def apply_teacher_sticker_layout(plan: list[dict], layouts: dict[int, dict],
                                 layout_fingerprint: str) -> list[dict]:
    """Attach one immutable PNG placement to each per-clip render plan."""
    result = copy.deepcopy(plan)
    for item in result:
        index = int(item["index"])
        layout = layouts[index]
        subtitles = dict(item.get("subtitles") or {})
        subtitles["marginV"] = layout["subtitleMarginV"]
        subtitles["positionBand"] = layout["subtitleBand"]
        item["subtitles"] = subtitles
        if layout.get("placementMode") == "disabled":
            from .sticker_authorization import validate_receipt
            try:
                authorization = validate_receipt(layout.get("disableAuthorization"), index=index,
                    record_id=str(item.get("recordId") or ""),
                    evidence_fingerprint=layout.get("evidenceFingerprint"))
            except ValueError as error:
                raise RenderGateError(str(error)) from error
            item["teacherSticker"] = None
            item["teacherStickerDisableAuthorization"] = copy.deepcopy(authorization)
            item["teacherStickerDisableEvidenceFingerprint"] = layout["evidenceFingerprint"]
            item["teacherStickerLayoutFingerprint"] = layout_fingerprint
            continue
        item["teacherSticker"] = {
            key: layout[key]
            for key in (
                "account", "assetId", "assetPath", "assetSha256",
                "evidenceFingerprint", "subjectPosition", "faceBand",
                "faceClearance", "placementZone", "subtitleBand",
                "subtitleFaceClearance",
                "confidence", "reason",
                "placementMode", "positionChanges", "x", "y", "width",
                "height", "anchor", "verticalPlacement",
                "canvasWidth", "canvasHeight",
            )
        }
        item["teacherSticker"]["subtitleMarginV"] = layout["subtitleMarginV"]
        # Preserve the visual decision at the actual encoder boundary.
        for key in ("visualPolicyVersion", "faceGapPixels", "scalePercent",
                    "nativeWidth", "nativeHeight", "configuredWidthRatio", "subtitleAdjustment", "visibleFitReview", "leftPlacementRejected"):
            if key in layout:
                item["teacherSticker"][key] = copy.deepcopy(layout[key])
        item["teacherSticker"]["approvedShiftDownPx"] = layout.get("approvedShiftDownPx", 0)
        item["teacherStickerLayoutFingerprint"] = layout_fingerprint
    return result


def apply_render_policy(plan: list[dict],
                        highlights: dict[int, dict | None] | None = None,
                        speech_activity: dict | None = None,
                        speech_activity_fp: str | None = None, *,
                        acoustic: bool = False) -> list[dict]:
    """给人工批准内容附加确定性的录制策略，不改写批准计划本体。

    字幕层只提供人工删除。自动层不再根据字幕或字词间隔猜测气口，
    长停顿使用独立 FSMN-VAD 审计。DBS 在精剪后的音频预演上计算整帧剪点。
    """
    result = copy.deepcopy(plan)
    for item in result:
        if highlights is not None and int(item["index"]) in highlights:
            item["hook"] = copy.deepcopy(highlights[int(item["index"])])
        cleanup = dict(item.get("cleanup") or {})
        whole_source = "wholeSourceRange" in item
        whole_source_partial_authorization = (
            (item.get("approvalAudit") or {}).get(
                "wholeSourcePartialEditAuthorization"))
        authorized_whole_source_partial_cut = False
        if whole_source:
            partial_ranges = cleanup.get("removeSourceRangesMs") or []
            if item.get("hook") or cleanup.get("removeUtteranceRanges"):
                raise RenderGateError(f"D{item.get('index')} 完整口播不能含裁切或前置高光")
            if partial_ranges:
                authorization = whole_source_partial_authorization or {}
                source_text = str(authorization.get("sourceText") or "").strip()
                approved_text = str(authorization.get("approvedText") or "").strip()
                if (len(partial_ranges) != 1
                        or str(partial_ranges[0].get("sourceText") or "").strip() != source_text
                        or authorization.get("authorizedBy") != "user"
                        or not source_text or not approved_text
                        or not authorization.get("requestId")):
                    raise RenderGateError(
                        f"D{item.get('index')} 完整口播含未获本任务单独授权的行内删字")
                authorized_whole_source_partial_cut = True
            cleanup["enabled"] = authorized_whole_source_partial_cut
        existing_ranges = [
            dict(value) for value in cleanup.get("removeSourceRangesMs") or []
            if not str(value.get("reason") or "").startswith("FSMN-VAD")
            and value.get("detector") != "short-pause"
        ]
        if not acoustic or whole_source:
            existing_ranges = _refine_human_partial_ranges(
                item, existing_ranges, speech_activity)
        speech_ranges, speech_conflict_audit = (
            resolve_verified_speech_no_speech_ranges(
                (speech_activity or {}).get("noSpeechRanges") or [],
                item.get("approvedSubtitles") or [],
                (speech_activity or {}).get("speechSegments") or [],
            ) if speech_activity and not whole_source else ([], [])
        )
        if acoustic and not whole_source:
            speech_ranges = [dict(r, detector="FSMN-VAD") for r in speech_ranges]
        ordinary = acoustic and not whole_source and bool(speech_activity and speech_activity.get("speechSegments"))
        cleanup["shortPauseEnabled"] = ordinary and cleanup.get("pauseMode") == "natural"
        cleanup["dbsCompact"] = ordinary and not cleanup["shortPauseEnabled"]
        if cleanup["shortPauseEnabled"] and item.get("approvedSubtitles"):
            # Keep brief voiced interjections distinct even when the 150 ms
            # guards merge them with adjacent speech in protectedSpeechIslands.
            lo = min(r["sourceStartMs"] for r in item["approvedSubtitles"])
            hi = max(r["sourceEndMs"] for r in item["approvedSubtitles"])
            cleanup["briefSpeechSegments"] = [
                [s["startMs"], s["endMs"]] for s in speech_activity["speechSegments"]
                if s["startMs"] < hi and s["endMs"] > lo
                and s["endMs"] - s["startMs"] <= MIN_NO_SPEECH_MS
            ]
        accounting = [value["accounting"] for value in speech_conflict_audit]
        unexplained_ms = sum(int(value["unexplainedMs"]) for value in accounting)
        if unexplained_ms:
            raise RenderGateError(
                f"D{item.get('index')} 静音候选账目存在 {unexplained_ms}ms 无法解释的差额")
        cleanup.update({
            # 禁用旧的字词时间戳 gap 检测；VAD 区间以显式人工层范围进入时间轴。
            "autoDetect": False,
            "maxPauseMs": 1000,
            "keepPauseMs": 0,
            "removeSourceRangesMs": [*existing_ranges, *speech_ranges],
            "protectedSpeechIslands": verified_speech_islands(
                (speech_activity or {}).get("speechSegments") or [],
                body_start=min(int(row["sourceStartMs"])
                               for row in item.get("approvedSubtitles") or []),
                body_end=max(int(row["sourceEndMs"])
                             for row in item.get("approvedSubtitles") or []),
            ) if item.get("approvedSubtitles") else [],
            "noSpeechDetection": {
                "detector": "fsmn-vad+waveform" if speech_activity else "not-supplied",
                "minNoSpeechMs": 1000,
                "comparison": "strictly_greater",
                "keepNoSpeechMs": 0,
                "removeAudioAndVideo": not whole_source or authorized_whole_source_partial_cut,
                "artifactFingerprint": speech_activity_fp,
                "rangesApplied": len(speech_ranges),
                "removedMs": sum(
                    value["endMs"] - value["startMs"] for value in speech_ranges),
            },
            "noSpeechReconciliation": {
                "priority": "verified-vad-speech-islands-over-asr-time-spans",
                "guardMs": VERIFIED_SPEECH_GUARD_MS,
                "residualNoSpeechThresholdMs": MIN_NO_SPEECH_MS,
                "residualComparison": "strictly_greater",
                "events": speech_conflict_audit,
                "candidateMs": sum(int(value["candidateMs"])
                                   for value in accounting),
                "appliedDeletionMs": sum(int(value["appliedDeletionMs"])
                                         for value in accounting),
                "verifiedSpeechProtectedMs": sum(
                    int(value["verifiedSpeechProtectedMs"])
                    for value in accounting),
                "discardedShortResidualMs": sum(
                    int(value["discardedShortResidualMs"])
                    for value in accounting),
                "unexplainedMs": unexplained_ms,
            },
            "maxResidualIslandMs": 150,
            "seamSmoothing": {
                "audioFadeMs": 20,
                "humanPrefixLeadInMs": HUMAN_PREFIX_LEAD_IN_MS,
                "audioFadePlacement": "inside-preserved-low-energy-lead-in",
                "videoTransition": "hard-cut",
            },
        })
        item["cleanup"] = cleanup
        subtitles = dict(item.get("subtitles") or {})
        subtitles.update({
            "fontSize": 85,
            "maxCharsPerLine": 13,
            "maxLines": 1,
            "titleWidthRatio": 0.8,
            "measureTitleWidth": True,
        })
        # 老师指令：特定素材人物占满全屏，标题移出画面（marginV 负值）等同不渲染标题。
        # 由字幕批准计划条目上的 subtitles.titleMarginV/titleSafeBottom 透传。
        for passthrough_key in ("titleMarginV", "titleSafeBottom"):
            if passthrough_key in (item.get("subtitles") or {}):
                subtitles[passthrough_key] = item["subtitles"][passthrough_key]
        item["subtitles"] = subtitles
        item["renderPolicyVersion"] = RENDER_POLICY_VERSION
    return result


def apply_reviewed_title_size(plan: list[dict], review: dict | None) -> list[dict]:
    """Apply a user's approved size preview without changing captions or artwork."""
    if not review:
        return plan
    version = review.get("version")
    if version == "title-size-preview-v1":
        if review.get("scale") != 0.8:
            raise RenderGateError("标题字号预览参数无效")
    elif version == "title-hierarchy-preview-v1":
        if review.get("scale") != 0.8 or review.get("subtitleScale") != 0.7:
            raise RenderGateError("标题主副层级预览参数无效")
    else:
        raise RenderGateError("标题字号预览版本无效")
    for prefix in ("preview", "baselinePlan"):
        path = Path(str(review.get(prefix + "Path") or ""))
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != review.get(prefix + "Sha256"):
            raise RenderGateError("已确认的标题预览或原字号凭证发生变化")
    baseline = read_json(Path(review["baselinePlanPath"]))
    by_index = {int(item["index"]): item for item in baseline}
    result = copy.deepcopy(plan)
    for item in result:
        old = by_index[int(item["index"])]
        if item.get("titleLines") != old.get("titleLines"):
            raise RenderGateError("标题文字或分行与字号预览不一致")
        subtitles = item["subtitles"]
        if version == "title-size-preview-v1":
            baseline_lines = old["titleLayout"]["lines"]
            subtitles["titleWidthRatio"] = 0.64
            subtitles["titleLineFontSizes"] = [round(line["fontSize"] * 0.8) for line in baseline_lines]
        else:
            if len(item.get("titleLines") or []) != 2:
                raise RenderGateError("主副标题预览必须包含两行标题")
            main_chars = len(re.sub(r"^[，。！？、；：,.!?\s]+|[，。！？、；：,.!?\s]+$", "", str(item["titleLines"][0])))
            subtitle_chars = len(re.sub(r"^[，。！？、；：,.!?\s]+|[，。！？、；：,.!?\s]+$", "", str(item["titleLines"][1])))
            if main_chars < 1 or subtitle_chars < 1:
                raise RenderGateError("主副标题预览包含空标题行")
            main_ratio = float(review.get("mainWidthRatio", 0.64))
            if not 0.4 <= main_ratio <= 0.8:
                raise RenderGateError("主标题预览宽度比例无效")
            ratios = [main_ratio, round(main_ratio * review["subtitleScale"] * subtitle_chars / main_chars, 4)]
            subtitles["titleWidthRatio"] = ratios[0]
            subtitles["titleLineWidthRatios"] = ratios
        if "titleMarginV" in review:
            margin = review["titleMarginV"]
            if type(margin) is not int or margin < 0:
                raise RenderGateError("标题预览确认的顶部位置参数无效")
            subtitles["titleMarginV"] = margin
        item["titleSizeReview"] = copy.deepcopy(review)
    return result


def _fingerprint(value) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _renderer_fingerprint() -> str:
    """渲染实现变化后自动让旧凭证失效。"""
    files = [
        ROOT / "pipeline" / "render.py",
        ROOT / "pipeline" / "cut_audio.py",
        ROOT / "pipeline" / "auto_splice.py",
        ROOT / "pipeline" / "short_pauses.py",
        ROOT / "pipeline" / "teacher_sticker.py",
        ROOT / "pipeline" / "sticker_visible_fit.py",
        ROOT / "scripts" / "newcut.mjs",
        ROOT / "scripts" / "runtime" / "cli" / "render-semantic-plan.mjs",
        ROOT / "scripts" / "runtime" / "cli" / "dbs-compact.mjs",
        ROOT / "scripts" / "runtime" / "packages" / "newcut-core"
        / "src" / "editing" / "subtitles.mjs",
        ROOT / "scripts" / "runtime" / "packages" / "newcut-core"
        / "src" / "editing" / "cleanup.mjs",
        ROOT / "scripts" / "runtime" / "packages" / "newcut-core"
        / "src" / "editing" / "timeline.mjs",
    ]
    digest = hashlib.sha256()
    for path in files:
        if not path.is_file():
            raise RenderGateError(f"缺少渲染器文件：{path}")
        digest.update(path.relative_to(ROOT).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _render_receipt_context(video: Path, source: Path) -> dict:
    if not video.is_file() or not source.is_file():
        raise RenderGateError("断点续渲缺少源视频或语义时间轴")
    return {
        "sourceVideoSha256": _file_sha256(video),
        "semanticSourceSha256": _file_sha256(source),
        "rendererSha256": _renderer_fingerprint(),
    }


def _probe_rendered_output(path: Path) -> dict:
    proc = run_cmd([
        str(FFPROBE_BIN), "-v", "error",
        "-show_entries",
        "format=duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate",
        "-of", "json", str(path),
    ], capture=True)
    try:
        payload = json.loads(proc.stdout.decode("utf-8"))
        video = next(
            stream for stream in payload["streams"]
            if stream.get("codec_type") == "video")
        has_audio = any(
            stream.get("codec_type") == "audio"
            for stream in payload["streams"])
        width = int(video["width"])
        height = int(video["height"])
        duration = float(payload["format"]["duration"])
        rate_value = video.get("avg_frame_rate") or video.get("r_frame_rate")
        numerator, denominator = str(rate_value).split("/", 1)
        frame_rate = float(numerator) / float(denominator)
    except (KeyError, StopIteration, TypeError, ValueError, json.JSONDecodeError):
        raise RuntimeError(f"成片媒体信息无法解析：{path.name}") from None
    if {width, height} != {1080, 1920}:
        raise RuntimeError(
            f"成片画幅不是标准1080p横/竖屏：{path.name}={width}x{height}")
    if not has_audio:
        raise RuntimeError(f"成片缺少音轨：{path.name}")
    if duration <= 1:
        raise RuntimeError(f"成片时长异常：{path.name}={duration:.3f}s")
    if not 10 <= frame_rate <= 120:
        raise RuntimeError(
            f"成片帧率异常：{path.name}={frame_rate:.3f}fps（允许 10-120fps）")
    return {
        "width": width,
        "height": height,
        "durationSec": round(duration, 3),
        "frameRate": round(frame_rate, 3),
        "hasAudio": True,
    }


def _write_render_receipt(receipt_path: Path, index: int, item: dict,
                          context: dict, output: Path, media: dict) -> None:
    write_json(receipt_path, {
        "schemaVersion": RENDER_RECEIPT_SCHEMA_VERSION,
        "index": index,
        "planFingerprint": _fingerprint(item),
        **context,
        "outputFile": output.name,
        "sizeBytes": output.stat().st_size,
        "sha256": _file_sha256(output),
        "media": media,
        "completedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    })


def _safe_output_from_receipt(out_dir: Path, file_name: object) -> Path | None:
    name = str(file_name or "")
    if not name or Path(name).name != name or not name.lower().endswith(".mp4"):
        return None
    return out_dir / name


def _validated_receipt_output(receipt_path: Path, out_dir: Path, index: int,
                              item: dict, context: dict) -> tuple[Path | None, str]:
    if not receipt_path.exists():
        return None, "缺少逐条渲染凭证"
    try:
        receipt = read_json(receipt_path)
    except (OSError, json.JSONDecodeError):
        return None, "逐条渲染凭证损坏"
    expected = {
        "schemaVersion": RENDER_RECEIPT_SCHEMA_VERSION,
        "index": index,
        "planFingerprint": _fingerprint(item),
        **context,
    }
    for key, value in expected.items():
        if receipt.get(key) != value:
            return None, f"凭证字段已变化：{key}"
    output = _safe_output_from_receipt(out_dir, receipt.get("outputFile"))
    if output is None or not output.is_file():
        return None, "凭证对应成片不存在"
    try:
        if output.stat().st_size != int(receipt.get("sizeBytes") or -1):
            return None, "成片大小与凭证不一致"
        if _file_sha256(output) != receipt.get("sha256"):
            return None, "成片哈希与凭证不一致"
    except (OSError, TypeError, ValueError):
        return None, "成片或凭证无法读取"
    try:
        media = _probe_rendered_output(output)
    except RuntimeError as error:
        return None, str(error)
    recorded_media = receipt.get("media") or {}
    try:
        media_changed = (
            media.get("width") != recorded_media.get("width")
            or media.get("height") != recorded_media.get("height")
            or media.get("hasAudio") != recorded_media.get("hasAudio")
            or abs(float(media.get("frameRate", 0))
                   - float(recorded_media.get("frameRate", -1))) > 0.01
            or abs(float(media.get("durationSec", 0))
                   - float(recorded_media.get("durationSec", -1))) > 0.05)
    except (TypeError, ValueError):
        media_changed = True
    if media_changed:
        return None, "成片媒体信息与凭证不一致"
    return output, "计划、源文件、渲染器、哈希和媒体校验均通过"


def _adopt_trusted_output(receipt_path: Path, out_dir: Path, index: int,
                          item: dict, context: dict,
                          trusted: dict) -> tuple[Path | None, str]:
    output = _safe_output_from_receipt(out_dir, trusted.get("file"))
    if output is None or not output.is_file():
        return None, "历史完整报告对应成片不存在"
    try:
        if output.stat().st_size != int(trusted.get("sizeBytes") or -1):
            return None, "历史完整报告中的成片大小已变化"
    except (OSError, TypeError, ValueError):
        return None, "历史完整报告中的成片无法读取"
    try:
        media = _probe_rendered_output(output)
    except RuntimeError as error:
        return None, str(error)
    _write_render_receipt(receipt_path, index, item, context, output, media)
    return output, "由匹配的完整渲染报告补建凭证"


def _trusted_prior_outputs(report: dict | None, *, expected_indexes: list[int],
                           approved_plan_fp: str,
                           highlight_fp: str | None,
                           speech_activity_fp: str,
                           teacher_sticker_fp: str,
                           layout_selection_fp: str,
                           layout_plan_fp: str) -> dict[int, dict]:
    """只允许当前全部指纹一致且无缺失的完整报告补建首批凭证。"""
    if not report or report.get("mode") != "full" or report.get("missing"):
        return {}
    checks = {
        "approvedPlanFingerprint": approved_plan_fp,
        "renderPolicyVersion": RENDER_POLICY_VERSION,
        "highlightSelectionFingerprint": highlight_fp,
        "speechActivityFingerprint": speech_activity_fp,
        "teacherStickerLayoutFingerprint": teacher_sticker_fp,
        "titleLayoutSelectionFingerprint": layout_selection_fp,
        "renderLayoutPlanFingerprint": layout_plan_fp,
    }
    if any(report.get(key) != value for key, value in checks.items()):
        return {}
    try:
        expected = sorted(int(index) for index in expected_indexes)
        if sorted(int(index) for index in report.get("expectedIndexes") or []) != expected:
            return {}
        rendered = {
            int(item["index"]): item for item in report.get("rendered") or []
            if item.get("index") is not None
        }
    except (KeyError, TypeError, ValueError):
        return {}
    if sorted(rendered) != expected:
        return {}
    return rendered


def render_clip(video: str, source: str, plan: str, output: str, *,
                log_file: Path | None = None) -> None:
    """单次 newcut render；外层超时覆盖长 HEVC 素材的正常编码时长。"""
    cmd = [
        NODE_EXE, "scripts/newcut.mjs", "render",
        "--video", video,
        "--transcript", source,
        "--plan", plan,
        "--output", output,
    ]
    if log_file is None:
        log_name = f"{Path(plan).stem}.log"
        log_file = Path(output) / "logs" / log_name
    run_cmd(cmd, cwd=str(ROOT), timeout=4 * 60 * 60, log_file=log_file)


def select_sample_plan(plan: list[dict], report: dict) -> list[dict]:
    """取最少1条、最多3条，合计覆盖改字、行内删除和整行删除。"""
    plan_by_index = {int(item["index"]): item for item in plan}
    fixed_indexes = [int(value) for value in report.get("requiredSampleIndexes") or []]
    if fixed_indexes:
        if len(fixed_indexes) != 3 or len(set(fixed_indexes)) != 3:
            raise RenderGateError("固定样片序号必须恰好是3个不重复序号")
        missing = [index for index in fixed_indexes if index not in plan_by_index]
        if missing:
            raise RenderGateError(f"固定样片不在批准计划中：{missing}")
        return [plan_by_index[index] for index in fixed_indexes]
    report_items = report.get("items") or []
    required = {"字幕改字", "行内删句", "整行删句"}

    def coverage(item):
        result = set()
        if item.get("textCorrectionCount", 0) > 0:
            result.add("字幕改字")
        if item.get("partialDeletionCount", 0) > 0:
            result.add("行内删句")
        if item.get("deletedCount", 0) > 0:
            result.add("整行删句")
        return result

    selected, covered = [], set()
    remaining = list(report_items)
    while covered != required and len(selected) < 3:
        remaining.sort(key=lambda item: len(coverage(item) - covered), reverse=True)
        match = next((item for item in remaining if coverage(item) - covered), None)
        if not match:
            break
        index = int(match.get("index", 0))
        if index not in plan_by_index:
            raise RenderGateError(f"样片 D{index} 不在批准计划中")
        selected.append(plan_by_index[index])
        covered |= coverage(match)
        remaining.remove(match)
    missing = required - covered
    if missing:
        raise RenderGateError(
            "样片缺少测试类型：" + "、".join(sorted(missing))
            + "；请在飞书准备对应修改并重新回读")
    return selected


def _rendered_files(out_dir: Path) -> dict[int, Path]:
    result = {}
    for file_name in sorted(glob.glob(str(out_dir / "*.mp4"))):
        path = Path(file_name)
        match = re.match(r"^(-?\d+)_", path.name)
        if match:
            result[int(match.group(1))] = path
    return result


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def project_relative_output_path(output: Path) -> str:
    """返回以项目目录名开头、可安全写入飞书的相对路径。"""
    root = ROOT.resolve()
    resolved = output.resolve()
    try:
        relative = resolved.relative_to(root)
    except ValueError as error:
        raise RenderGateError(f"成片不在项目目录内：{resolved}") from error
    return f"{root.name}/{relative.as_posix()}"


def absolute_output_path(output: Path) -> str:
    """返回本机绝对路径（正斜杠形式），用于回写飞书成片路径。"""
    resolved = output.resolve()
    if not resolved.exists():
        raise RenderGateError(f"成片文件不存在，无法回写路径：{resolved}")
    return resolved.as_posix()


def publish_directory(video: str | Path, batch_id: str,
                      retest_id: str | None = None) -> Path:
    """Return ``out/YYYY-MM-DD/<batch-id>`` for a published batch.

    The date comes from the immutable batch id rather than the source file or
    render time.  A retry on a later day therefore remains beside its original
    batch, while a retest stays isolated one level below that batch.

    ``video`` remains in the signature for compatibility with existing callers;
    source names are deliberately no longer part of the published path.
    """
    del video
    match = re.search(r"(?<!\d)(20\d{6})(?!\d)", str(batch_id))
    if not match:
        raise RenderGateError(f"批次号无法提取日期：{batch_id}")
    compact_date = match.group(1)
    try:
        time.strptime(compact_date, "%Y%m%d")
    except ValueError as error:
        raise RenderGateError(f"批次号包含无效日期：{batch_id}") from error
    date_folder = (
        f"{compact_date[:4]}-{compact_date[4:6]}-{compact_date[6:8]}"
    )
    path = ROOT / "out" / date_folder / batch_id
    return path / retest_id if retest_id else path


def publish_rendered_files(rendered: dict[int, Path], expected_indexes: list[int],
                           publish_dir: Path) -> dict[int, Path]:
    """幂等发布成片；同名同内容复用，不同内容拒绝覆盖。"""
    publish_dir.mkdir(parents=True, exist_ok=True)
    result = {}
    for index in expected_indexes:
        source = Path(rendered[index])
        target = publish_dir / source.name
        if target.exists():
            if (_file_sha256(source) != _file_sha256(target)):
                raise RenderGateError(f"{target} 已存在不同内容，拒绝覆盖")
        else:
            shutil.copy2(source, target)
        result[index] = target
    return result


def _validate_outputs(out_dir: Path, plan: list[dict], *,
                      receipt_dir: Path | None = None) -> tuple[dict[int, Path], list[int]]:
    if receipt_dir is None:
        rendered = _rendered_files(out_dir)
    else:
        rendered = {}
        for item in plan:
            index = int(item["index"])
            receipt_path = receipt_dir / f"D{index}.json"
            if not receipt_path.exists():
                continue
            try:
                receipt = read_json(receipt_path)
            except (OSError, json.JSONDecodeError):
                continue
            output = _safe_output_from_receipt(
                out_dir, receipt.get("outputFile"))
            if output is not None and output.is_file():
                rendered[index] = output
    expected = [int(item["index"]) for item in plan]
    missing = [index for index in expected if index not in rendered]
    return rendered, missing


def _merge_render_failures(plan: list[dict], missing_indexes: list[int],
                           isolated_failures: list[dict]) -> list[dict]:
    """将“未生成文件”和逐条渲染异常合并成统一报告。

    ``_validate_outputs`` 返回的 missing 是序号列表，不是异常字典。
    逐条渲染捕获到的具体错误优先于通用的“未生成成片”说明。
    """
    titles = {int(item["index"]): str(item.get("title") or "") for item in plan}
    failures = {
        int(index): {
            "index": int(index),
            "title": titles.get(int(index), ""),
            "error": "未生成成片文件",
        }
        for index in missing_indexes
    }
    for item in isolated_failures:
        index = int(item["index"])
        failures[index] = {
            "index": index,
            "title": str(item.get("title") or titles.get(index, "")),
            "error": str(item.get("error") or "未生成成片文件"),
        }
    return [failures[index] for index in sorted(failures)]


def _retry_encoded_audio(item, output, timing, check, video, source, out_dir, receipt_dir):
    """Keep the first render intact until a replacement passes all gates."""
    from .auto_splice import retry_cut

    candidate = retry_cut(item, timing, check, video)
    if candidate is None:
        return check
    index = int(item["index"])
    print(f"[气口自修] D{index} 已从原片重选切点，正在独立重编码和复核…", flush=True)
    with tempfile.TemporaryDirectory(prefix=f".repair-D{index}-", dir=out_dir) as temp:
        work = Path(temp)
        plan_path = work / "candidate.json"
        write_json(plan_path, [candidate])
        render_clip(str(video), str(source), str(plan_path), str(work))
        replacement = _rendered_files(work).get(index)
        if not replacement:
            raise RenderGateError(f"D{index} 自动修复未生成候选视频")
        media = _probe_rendered_output(replacement)
        resolved = read_json(work / "edit-plans.json")[0]
        if resolved["subtitleIntegrityAudit"]["status"] != "passed":
            raise RenderGateError("重剪候选未能完整保留批准字幕")
        actual = cut_audio.output_timing(resolved)
        new_check = cut_audio.check_output(candidate, replacement, actual, video=video)
        if new_check["blocking"]:
            check["retry"] = {"accepted": False, "issues": new_check["issues"]}
            return check
        new_check["retry"] = {"accepted": True, "previousIssues": check["issues"],
                              "edits": candidate["cleanup"]["autoSplice"]["encodedRetry"]}
        media["cutTiming"] = actual
        media["autoRepair"] = new_check["retry"]
        if receipt_dir is not None:
            receipt_path = receipt_dir / f"D{index}.json"
            receipt = read_json(receipt_path)
            receipt.update(sizeBytes=replacement.stat().st_size, sha256=_file_sha256(replacement),
                           media=media, completedAt=time.strftime("%Y-%m-%d %H:%M:%S"))
        else:
            plans = read_json(out_dir / "edit-plans.json")
            previous = next(p for p in plans if int(p["index"]) == index)
            generated_ass = Path(resolved.get("subtitleFile") or "")
            if generated_ass.is_file() and generated_ass.resolve().is_relative_to(work.resolve()):
                final_ass = out_dir / "subtitles" / generated_ass.name
                final_ass.parent.mkdir(exist_ok=True)
                os.replace(generated_ass, final_ass)
                resolved["subtitleFile"] = str(final_ass)
            else:
                resolved["subtitleFile"] = None
            resolved.update(videoFile=str(output))
            previous.update(resolved)
            clips_path = out_dir / "resolved-clips.json"
            if clips_path.is_file() and (work / "resolved-clips.json").is_file():
                clips = read_json(clips_path)
                updated = read_json(work / "resolved-clips.json")[0]
                write_json(clips_path, [updated if int(c["index"]) == index else c for c in clips])
        write_json(out_dir / f"cut-audio-final-D{index}.json", candidate)
        os.replace(replacement, output)
        if receipt_dir is not None:
            write_json(receipt_path, receipt)
        else:
            write_json(out_dir / "edit-plans.json", plans)
        return new_check


def audit_render_audio(plan, rendered, out_dir, receipt_dir, report, *, video=None, source=None):
    """Check the actual encoded media before either sample approval or publication."""
    ordinary = [item for item in plan if "acousticAudit" in item["cleanup"]]
    if not ordinary:
        return
    timings = {}
    if receipt_dir is None:
        timings = {int(row["index"]): cut_audio.output_timing(row)
                   for row in read_json(out_dir / "edit-plans.json")}
    reviews = []
    for item in ordinary:
        index = int(item["index"])
        print(f"[气口] D{index} 剪后识别中…", flush=True)
        try:
            timing = (read_json(receipt_dir / f"D{index}.json")["media"]["cutTiming"]
                      if receipt_dir is not None else timings[index])
            check = cut_audio.check_output(item, rendered[index], timing, video=video)
            if check["blocking"] and video and source:
                check = _retry_encoded_audio(item, rendered[index], timing, check,
                                             video, source, out_dir, receipt_dir)
                for entry in report.get("rendered", []):
                    if int(entry["index"]) == index:
                        entry["sizeBytes"] = rendered[index].stat().st_size
        except (RuntimeError, OSError, ImportError, KeyError, ValueError) as exc:
            check = {"index": index, "blocking": True, "error": str(exc), "issues": []}
        reviews.append(check)
        if check["blocking"]:
            report["missing"].append({
                "index": index, "title": item["title"],
                "error": check.get("error") or "自动修复后仍有未通过的接缝，成片已隔离，见 cut-audio-review.json"})
        print(f"      D{index} 自动复核 {check.get('resolvedAutomatically', 0)} 处，"
              f"未通过 {len(check['issues'])} 处，阻断={check['blocking']}")
    audit_path = out_dir / "cut-audio-review.json"
    write_json(audit_path, reviews)
    report["cutAudioReview"] = {"path": str(audit_path), "checked": len(reviews),
                                "issues": sum(len(r["issues"]) for r in reviews),
                                "automaticChecks": sum(r.get("resolvedAutomatically", 0) for r in reviews),
                                "verifiedRetries": sum(bool(r.get("retry", {}).get("accepted")) for r in reviews),
                                "blocking": any(r["blocking"] for r in reviews)}


def _approve_samples(batch_id: str, directory: Path, plan_fp: str,
                     highlight_fp: str | None, speech_activity_fp: str,
                     teacher_sticker_fp: str,
                     layout_selection_fp: str,
                     layout_plan_fp: str) -> int:
    report_path = directory / "sample-render-report.json"
    if not report_path.exists():
        raise RenderGateError("还没有样片报告，请先运行 --sample")
    report = read_json(report_path)
    if report.get("approvedPlanFingerprint") != plan_fp:
        raise RenderGateError("样片对应的批准计划已经变化，请重新录制样片")
    if report.get("renderPolicyVersion") != RENDER_POLICY_VERSION:
        raise RenderGateError("样片使用的是旧录制策略，请按当前规则重新录制样片")
    if report.get("highlightSelectionFingerprint") != highlight_fp:
        raise RenderGateError("高光选择已经变化，请重新录制样片")
    if report.get("speechActivityFingerprint") != speech_activity_fp:
        raise RenderGateError("无语音检测结果已经变化，请重新录制样片")
    if report.get("teacherStickerLayoutFingerprint") != teacher_sticker_fp:
        raise RenderGateError("老师介绍贴片布局已经变化，请重新录制样片")
    if report.get("titleLayoutSelectionFingerprint") != layout_selection_fp:
        raise RenderGateError("标题语义布局已经变化，请重新录制样片")
    if report.get("renderLayoutPlanFingerprint") != layout_plan_fp:
        raise RenderGateError("标题渲染布局计划已经变化，请重新录制样片")
    expected = set(report.get("expectedIndexes") or [])
    rendered = {item.get("index") for item in report.get("rendered") or []}
    if not 1 <= len(expected) <= 3 or expected != rendered or report.get("missing"):
        raise RenderGateError("样片未完整产出，不能登记人工验收")
    approval = {
        "batchId": batch_id,
        "approvedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "approvedPlanFingerprint": plan_fp,
        "renderPolicyVersion": RENDER_POLICY_VERSION,
        "highlightSelectionFingerprint": highlight_fp,
        "speechActivityFingerprint": speech_activity_fp,
        "teacherStickerLayoutFingerprint": teacher_sticker_fp,
        "titleLayoutSelectionFingerprint": layout_selection_fp,
        "renderLayoutPlanFingerprint": layout_plan_fp,
        "sampleIndexes": sorted(expected),
        "sampleReport": "sample-render-report.json",
        "decision": "用户已人工验收画面、声音、字幕和删句结果",
    }
    write_json(directory / "sample-approval.json", approval)
    print(f"[样片验收] 已登记 D{','.join(map(str, sorted(expected)))}；现在允许整批录制")
    return 0


def _main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="录制环节（只消费布局批准计划）")
    parser.add_argument("--job", required=True, help="batch-id")
    parser.add_argument("--sample", action="store_true", help="固定录制3条差异化样片")
    parser.add_argument("--approve-samples", action="store_true",
                        help="用户看完样片后登记验收，不执行录制")
    parser.add_argument("--only", default=None, help='开发诊断子集："1,3,5"；不发布、不推进阶段')
    parser.add_argument("--out", default=None, help="调试输出目录；不发布、不推进阶段")
    parser.add_argument("--diagnose", action="store_true", help="逐条录制定位坏 clip")
    parser.add_argument("--workflow-full", action="store_true",
                        help="Hermes 受控流程直接整批录制（需要 --run-id）")
    parser.add_argument("--run-id", default="",
                        help="manifest 中的本轮编排 run-id")
    args = parser.parse_args()

    manifest = read_manifest(args.job)
    if manifest.get("singleRender") or manifest.get("renderTask"):
        from .render_tasks import verify
        verify(args.job)
    if manifest.get("stage") != "layout_ready":
        raise RenderGateError(
            f"批次 {args.job} 当前 stage={manifest.get('stage')}，正式录制必须是 layout_ready")
    directory = job_dir(args.job)
    manifest_artifacts = manifest.get("artifacts") or {}
    source = directory / manifest_artifacts.get(
        "legacyTimeline", "semantic-source.json")
    approved_path = directory / "subtitle-approved-plan.json"
    report_path = directory / "subtitle-readback-report.json"
    selection_path = directory / "title-layout-selection.json"
    layout_plan_path = directory / "render-layout-plan.json"
    if (not approved_path.exists() or not report_path.exists()
            or not selection_path.exists() or not layout_plan_path.exists()):
        raise RenderGateError(
            "缺少字幕批准或标题布局产物；请依次运行 subtitle_reader 和 title_layout")
    approved_plan = read_json(approved_path)
    readback_report = read_json(report_path)
    publish_lexicon = load_publish_lexicon()
    try:
        assert_render_plan_clean(approved_plan, publish_lexicon)
    except PublishTextPolicyError as error:
        raise RenderGateError(str(error)) from None
    plan_fp = _fingerprint(approved_plan)
    expected_fp = (manifest.get("artifacts") or {}).get("subtitleApprovedPlanFingerprint")
    if expected_fp != plan_fp or readback_report.get("approvedPlanFingerprint") != plan_fp:
        raise RenderGateError("字幕批准计划指纹不一致，拒绝录制")
    if any(not item.get("approvedSubtitles") for item in approved_plan):
        raise RenderGateError("批准计划缺少 approvedSubtitles，拒绝回退本地字幕")
    selection = read_json(selection_path)
    plan = read_json(layout_plan_path)
    selection_fp = _fingerprint(selection)
    layout_plan_fp = _fingerprint(plan)
    artifacts = manifest.get("artifacts") or {}
    validate_title_layout_policy(selection, plan, artifacts)
    if selection.get("approvedPlanFingerprint") != plan_fp:
        raise RenderGateError("标题布局不属于当前字幕批准计划")
    if artifacts.get("titleLayoutSelectionFingerprint") != selection_fp:
        raise RenderGateError("标题布局选择指纹不一致，拒绝录制")
    if artifacts.get("renderLayoutPlanFingerprint") != layout_plan_fp:
        raise RenderGateError("标题渲染计划指纹不一致，拒绝录制")
    if len(plan) != len(approved_plan):
        raise RenderGateError("标题渲染计划条数与字幕批准计划不一致")
    whole_source = (manifest.get("isolatedTopics") or {}).get("wholeSource") is True
    for base, layout in zip(approved_plan, plan):
        if int(base["index"]) != int(layout["index"]):
            raise RenderGateError("标题渲染计划顺序与字幕批准计划不一致")
        if whole_source and (not base.get("wholeSourceRange")
                             or layout.get("wholeSourceRange") != base["wholeSourceRange"]):
            raise RenderGateError("完整口播缺少原片全长边界，请重新编译字幕终稿和标题布局")
        if (title_disabled(base.get("title"))
                and (layout.get("titleLines") or [])):
            raise RenderGateError(f"D{base['index']} 已关闭标题但标题布局未清空")
        if (not title_disabled(base.get("title"))
                and "".join(layout.get("titleLines") or [])
                != str(base.get("title") or "").strip()):
            raise RenderGateError(f"D{base['index']} 标题布局不能还原飞书标题")
        if not title_disabled(base.get("title")) and not layout.get("titleHighlightPhrase"):
            raise RenderGateError(f"D{base['index']} 缺少标题标黄词")
    highlights, highlight_fp = load_highlight_selection(
        directory, approved_plan, plan_fp)
    speech_activity, speech_activity_fp = load_speech_activity(
        args.job, directory, manifest)
    teacher_stickers, teacher_sticker_fp = load_teacher_sticker_layout(
        args.job, directory, manifest, plan)

    if args.approve_samples:
        return _approve_samples(
            args.job, directory, plan_fp, highlight_fp, speech_activity_fp,
            teacher_sticker_fp, selection_fp, layout_plan_fp)

    mode = "full"
    if args.sample:
        if args.only or args.out or args.diagnose:
            raise RenderGateError("--sample 不能与 --only/--out/--diagnose 同时使用")
        plan = select_sample_plan(plan, readback_report)
        mode = "sample"
    elif args.only:
        only = {int(value) for value in args.only.split(",") if value.strip()}
        plan = [item for item in plan if int(item["index"]) in only]
        if not plan:
            raise RenderGateError("--only 过滤后为空，请检查序号")
        mode = "debug"
    elif args.workflow_full:
        if not workflow_full_authorized(manifest, args.run_id):
            raise RenderGateError(
                "--workflow-full 只能由统一流程在 rendering 状态下持有有效 run-id 调用")
    else:
        approval_path = directory / "sample-approval.json"
        if not approval_path.exists():
            raise RenderGateError("整批录制前必须先运行 --sample，并在用户验收后运行 --approve-samples")
        approval = read_json(approval_path)
        if approval.get("approvedPlanFingerprint") != plan_fp:
            raise RenderGateError("批准计划已变化，必须重新录制并验收三条样片")
        if approval.get("speechActivityFingerprint") != speech_activity_fp:
            raise RenderGateError("无语音检测结果已变化，必须重新录制并验收样片")
        if approval.get("teacherStickerLayoutFingerprint") != teacher_sticker_fp:
            raise RenderGateError("老师介绍贴片布局已变化，必须重新录制并验收样片")
        if approval.get("titleLayoutSelectionFingerprint") != selection_fp:
            raise RenderGateError("标题布局已变化，必须重新录制并验收样片")
        if approval.get("renderLayoutPlanFingerprint") != layout_plan_fp:
            raise RenderGateError("标题渲染计划已变化，必须重新录制并验收样片")

    if args.out:
        out_dir = Path(args.out)
    elif mode == "sample":
        out_dir = directory / "sample-out"
    elif mode == "debug":
        out_dir = directory / "debug-out"
    else:
        out_dir = directory / "out"
    plan_name = "sample-render-plan.json" if mode == "sample" else "render-plan.json"
    plan_path = directory / plan_name
    plan = apply_render_policy(
        plan, highlights, speech_activity, speech_activity_fp, acoustic=True)
    if any("wholeSourceRange" not in item for item in plan):
        print("[气口] 正在用本地 Paraformer 和原声波形核对人工删字、删行…", flush=True)
        try:
            cut_audio.refine_plan(plan, read_json(source), manifest["sourcePath"])
        except (RuntimeError, OSError, ImportError) as exc:
            raise RenderGateError(f"气口原声复核失败，已停止录制：{exc}") from exc
    plan = apply_reviewed_title_size(plan, manifest.get("titleSizeReview"))
    plan = apply_teacher_sticker_layout(
        plan, teacher_stickers, teacher_sticker_fp)
    write_json(plan_path, plan)
    print(f"[录制:{mode}] {args.job}：{len(plan)} 条 → {out_dir}")

    report_file = (directory / "sample-render-report.json" if mode == "sample"
                   else directory / "render-report.json")
    prior_report = None
    if args.workflow_full and report_file.exists():
        try:
            prior_report = read_json(report_file)
        except (OSError, json.JSONDecodeError):
            prior_report = None
    expected_indexes = [int(item["index"]) for item in plan]
    trusted_outputs = _trusted_prior_outputs(
        prior_report,
        expected_indexes=expected_indexes,
        approved_plan_fp=plan_fp,
        highlight_fp=highlight_fp,
        speech_activity_fp=speech_activity_fp,
        teacher_sticker_fp=teacher_sticker_fp,
        layout_selection_fp=selection_fp,
        layout_plan_fp=layout_plan_fp,
    ) if args.workflow_full else {}
    report = {
        "batchId": args.job,
        "mode": mode,
        "renderedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "approvedPlanFingerprint": plan_fp,
        "renderPolicyVersion": RENDER_POLICY_VERSION,
        "highlightSelectionFingerprint": highlight_fp,
        "speechActivityFingerprint": speech_activity_fp,
        "teacherStickerLayoutFingerprint": teacher_sticker_fp,
        "titleLayoutSelectionFingerprint": selection_fp,
        "renderLayoutPlanFingerprint": layout_plan_fp,
        "expected": len(plan),
        "expectedIndexes": expected_indexes,
        "rendered": [],
        "missing": [],
        "diagnose": None,
        "resume": [],
    }
    started = time.time()
    video = manifest["sourcePath"]

    if args.diagnose:
        diag_dir = out_dir / "render-diagnose"
        report["diagnose"] = str(diag_dir)
        for item in plan:
            sub_dir = diag_dir / f"clip-{item['index']}"
            sub_plan = sub_dir / "plan.json"
            write_json(sub_plan, [item])
            print(f"      [诊断] 录制 {item['index']} {item['title']} …")
            try:
                render_clip(video, str(source), str(sub_plan), str(sub_dir))
                if "acousticAudit" in item["cleanup"]:
                    timing = cut_audio.output_timing(read_json(sub_dir / "edit-plans.json")[0])
                    check = cut_audio.check_output(
                        item, _rendered_files(sub_dir)[int(item["index"])], timing, video=video)
                    if check["blocking"]:
                        check = _retry_encoded_audio(
                            item, _rendered_files(sub_dir)[int(item["index"])], timing,
                            check, video, source, sub_dir, None)
                    write_json(sub_dir / "cut-audio-review.json", check)
                    if check["blocking"]:
                        raise RenderGateError("剪后语音检查未通过")
                print(f"      ✅ {item['index']} 成功")
            except RuntimeError as error:
                print(f"      ❌ {item['index']} 失败：{error}")
                report["missing"].append({
                    "index": item["index"], "title": item["title"],
                    "error": str(error)[:300],
                })
        write_json(directory / "render-diagnose-report.json", report)
        return 1 if report["missing"] else 0

    isolated_failures = []
    if args.workflow_full:
        isolated_failures = render_workflow_items(
            video, source, plan, out_dir, directory / "workflow-render-plans",
            trusted_outputs=trusted_outputs,
            resume_audit=report["resume"])
    else:
        render_clip(video, str(source), str(plan_path), str(out_dir))
    receipt_dir = (directory / RENDER_RECEIPT_DIR) if args.workflow_full else None
    rendered, missing = _validate_outputs(
        out_dir, plan, receipt_dir=receipt_dir)
    report["rendered"] = [{
        "index": index,
        "file": path.name,
        "sizeBytes": path.stat().st_size,
    } for index, path in sorted(rendered.items()) if index in report["expectedIndexes"]]
    report["missing"] = _merge_render_failures(plan, missing, isolated_failures)
    report["resumeSummary"] = {
        "reused": sum(item.get("action") == "reused" for item in report["resume"]),
        "rendered": sum(item.get("action") == "rendered" for item in report["resume"]),
    }
    if not report["missing"]:
        audit_render_audio(plan, rendered, out_dir, receipt_dir, report, video=video, source=source)
    report["durationSec"] = round(time.time() - started)
    write_json(report_file, report)
    if report["missing"]:
        print(f"❌ {len(report['missing'])} 条成片未通过交付检查：{report['missing']}")
        return 1

    if args.workflow_full:
        assert_current_run(args.job, args.run_id)
    if mode != "full" or args.out:
        print(f"[完成:{mode}] {len(plan)} 条 → {out_dir}；未发布、未推进 stage")
        return 0

    from .render_tasks import publication_lock
    with publication_lock(args.job):
        if args.workflow_full:
            assert_current_run(args.job, args.run_id)
        # Date/batch-scoped publishing keeps the top-level output browsable while
        # preventing stale files from another batch leaking into a retest.
        if manifest.get("singleRender") or manifest.get("renderTask"):
            from .render_tasks import verify
            verify(args.job)
        retest = (manifest.get("orchestration") or {}).get("retest") or {}
        active_retest_id = str(retest.get("id") or "") if retest.get("active") else ""
        publish_dir = publish_directory(video, args.job, active_retest_id or None)
        published = publish_rendered_files(
            rendered, report["expectedIndexes"], publish_dir)
        from .feishu_sync import write_rendered_paths
        approved_by_index = {int(item["index"]): item for item in approved_plan}
        remote_batch_id = str(retest.get("sourceBatchId") or args.job)
        write_rendered_paths(remote_batch_id, [{
            "index": index,
            "recordId": approved_by_index[index].get("recordId"),
            "path": absolute_output_path(path),
        } for index, path in sorted(published.items())],
            **({"record_key": manifest["renderTask"]["sourceRoundKey"],
                "expected_fingerprint": manifest["renderTask"]["readbackFingerprint"]}
               if manifest.get("renderTask") else {}))
        advance_stage(args.job, "rendered", artifacts={
            "out": "out",
            "publishOut": str(publish_dir),
            "renderReport": "render-report.json",
            "rendered": len(plan),
            "sampleApproval": "sample-approval.json" if (directory / "sample-approval.json").exists() else None,
        })
        current_manifest = read_manifest(args.job)
        current_orchestration = current_manifest.get("orchestration") or {}
        if current_orchestration.get("state") == "rendering":
            current_orchestration["state"] = "planning_covers"
            current_orchestration["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
            update_manifest(args.job, orchestration=current_orchestration,
                            status="ok", error=None)
        print(f"[完成] {len(plan)} 条成片（{report['durationSec']}s）→ {publish_dir}")
        return 0


def assert_current_run(batch_id, run_id):
    if not workflow_full_authorized(read_manifest(batch_id), run_id):
        raise RenderGateError("制作任务已暂停、取消或运行编号变化；保留本地结果，禁止发布或回写")


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--job")
    args, _ = parser.parse_known_args()
    if not args.job:
        return _main()
    from .workflow import workflow_lock, WorkflowLocked
    try:
        # A separate execution lock spans encoding without blocking stop/cancel.
        with workflow_lock(args.job, lock_name=".render.lock", recover_stale=False):
            return _main()
    except WorkflowLocked as error:
        raise RenderGateError("同一任务已有渲染进程，不能重复启动") from error


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RenderGateError as error:
        print(f"❌ {error}")
        sys.exit(3)
