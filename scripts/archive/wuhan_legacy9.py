#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""武汉旧批次 9 条遗留选题的一次性迁移工具。

只允许五个子命令：snapshot / master / align / verify / seal。
本工具故意硬编码批次、素材和标题布局，不得推广为主流程入口。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from fractions import Fraction
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import feishu_sync  # noqa: E402
from pipeline.config import FFMPEG_BIN, FFPROBE_BIN, ensure_utf8_stdout  # noqa: E402
from pipeline.core.chinese import to_simplified  # noqa: E402
from pipeline.core.job import read_manifest, update_manifest  # noqa: E402
from pipeline.core.utils import atomic_write, is_punct, read_json, write_json  # noqa: E402
from pipeline.subtitle_reader import (  # noqa: E402
    _fingerprint as plan_fingerprint,
    compile_approved_plan,
)
from pipeline.title_layout import apply_proposals, prepare_task  # noqa: E402


REMOTE_BATCH_FRAGMENT = "b20260810_174915_9048"
JOB_ID = "b20260826_wuhan_legacy9"
EXPECTED_INDEXES = (2, 3, 7, 8, 11, 12, 21, 22, 31)
EXPECTED_STATUS_COUNTS = {"选中": 9, "弃选": 25}
EXPECTED_FINAL_LINES = 310
EXPECTED_DELETED_LINES = 110
EXPECTED_CHANGED_LINES = 139
EXPECTED_MASTER_DURATION_MS = 7_353_229
CONFIRMED_TITLE_CHANGE_INDEXES = (2, 3, 7, 8, 11, 12, 21, 22, 28, 29, 31)

SOURCES = (
    ROOT / "素材" / "260808武汉沙龙" / "C3004.MP4",
    ROOT / "素材" / "260808武汉沙龙" / "C3005.MP4",
    ROOT / "素材" / "260808武汉沙龙" / "C3006.MP4",
)
MASTER = ROOT / "workspace" / "raw" / "wuhan-salon-20260808-master.mp4"
MASTER_MAP = ROOT / "workspace" / "raw" / "wuhan-salon-20260808-master.sources.json"
JOB_DIR = ROOT / "jobs" / JOB_ID
SNAPSHOT_PATH = JOB_DIR / "legacy-feishu-final.json"
RUNBOOK_PATH = ROOT / "docs" / "wuhan-legacy-9-render-runbook.md"
PRE_TITLE_SNAPSHOT_PATH = JOB_DIR / "legacy-feishu-final.pre-title-change.json"
PRE_TITLE_RUNBOOK_PATH = ROOT / "docs" / "wuhan-legacy-9-render-runbook.pre-title-change.md"
FULL_RENDER_ADDENDUM_PATH = ROOT / "docs" / "wuhan-legacy-9-full-render-addendum.md"
SIMPLIFIED_OVERRIDE_PATH = JOB_DIR / "simplified-chinese-override.json"
SEAL_PATH = JOB_DIR / "legacy-run-report.json"
OLD_EXPORT = ROOT / "all_records.json"

TITLE_LAYOUTS = {
    2: (["做事别追求一百分", "七十分也能成功"], "七十分"),
    3: (["罗汉是毕业的学生", "菩萨是助教，佛是校长"], "菩萨是助教"),
    7: (["千万要敢想敢做", "想完就想着怎么实现"], "敢想敢做"),
    8: (["冥王星一宫的人", "经历过重创"], "经历过重创"),
    11: (["禅宗是中国的", "顿悟是量变到质变"], "顿悟"),
    12: (["顿悟是渐修的质变，不是凭空而来", "红尘中修行才是最高境界"], "红尘中修行"),
    21: (["以后知识很廉价", "能隔离信息是本事"], "隔离信息"),
    22: (["第一次睡寺庙", "遇到浪费粮食的人"], "浪费粮食"),
    31: (["三元至少一个一样", "磨合成本低"], "磨合成本低"),
}

LINE_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\]\s+(.*?)\s*$")
SOURCE_RE = re.compile(
    r"\[((?:\d{2}:)?\d{2}:\d{2})[–-]((?:\d{2}:)?\d{2}:\d{2})\]"
)
TITLE_PREFIX_RE = re.compile(r"^D\d+｜")


class LegacyError(RuntimeError):
    pass


def _sha(value) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _run(command: list[str], *, timeout: int = 14_400) -> subprocess.CompletedProcess:
    result = subprocess.run(
        command, cwd=ROOT, capture_output=True, timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode:
        tail = result.stderr.decode("utf-8", errors="replace")[-3000:]
        raise LegacyError(f"命令失败（exit {result.returncode}）：{command[0]}\n{tail}")
    return result


def _probe(path: Path) -> dict:
    result = _run([
        str(FFPROBE_BIN), "-v", "error", "-show_entries",
        "format=filename,start_time,duration,size:stream=index,codec_type,codec_name,profile,pix_fmt,width,height,r_frame_rate,avg_frame_rate,time_base,start_time,duration,sample_rate,channels,channel_layout",
        "-of", "json", str(path),
    ])
    return json.loads(result.stdout.decode("utf-8", errors="strict"))


def _snapshot_rows(rows: list[dict]) -> list[dict]:
    return [{
        "index": int(row["index"]),
        "recordId": str(row.get("recordId") or ""),
        "batch": str(row.get("batch") or ""),
        "title": str(row.get("title") or ""),
        "coreViewpoint": str(row.get("coreViewpoint") or ""),
        "source": str(row.get("source") or ""),
        "uRange": str(row.get("uRange") or ""),
        "content": str(row.get("content") or ""),
        "status": str(row.get("status") or "待选"),
        "account": list(row.get("account") or []),
    } for row in sorted(rows, key=lambda item: int(item["index"]))]


def _fetch_remote_rows() -> list[dict]:
    records, page_token = [], ""
    while True:
        path = (
            f"/bitable/v1/apps/{feishu_sync.FEISHU_BASE_TOKEN}/tables/"
            f"{feishu_sync.FEISHU_TABLE_ID}/records?page_size=500"
        )
        if page_token:
            path += f"&page_token={page_token}"
        response = feishu_sync._api("GET", path)
        records.extend(response.get("items", []))
        page_token = response.get("page_token", "")
        if not page_token:
            break
    rows = []
    for record in records:
        fields = record.get("fields", {})
        batch = str(fields.get(feishu_sync.COL_BATCH, ""))
        if REMOTE_BATCH_FRAGMENT not in batch:
            continue
        try:
            index = int(fields.get(feishu_sync.COL_INDEX))
        except (TypeError, ValueError):
            raise LegacyError("武汉旧批次存在无效序号") from None
        rows.append({
            "index": index,
            "recordId": str(record.get("record_id") or ""),
            "batch": batch,
            "title": feishu_sync._text_field(fields.get(feishu_sync.COL_TITLE)),
            "coreViewpoint": feishu_sync._text_field(fields.get("核心观点")),
            "source": feishu_sync._text_field(fields.get("来源")),
            "uRange": feishu_sync._text_field(fields.get("U编号区间")),
            "content": feishu_sync._text_field(fields.get(feishu_sync.COL_CONTENT)),
            "status": str(fields.get(feishu_sync.COL_STATUS, "待选")),
            "account": list(fields.get(feishu_sync.COL_ACCOUNT) or []),
        })
    return _snapshot_rows(rows)


def _parse_lines(content: str) -> list[dict]:
    parsed = []
    occurrence = Counter()
    for line_no, raw in enumerate(str(content).splitlines(), 1):
        if not raw.strip():
            continue
        match = LINE_RE.fullmatch(raw.rstrip())
        if not match:
            raise LegacyError(f"终稿第{line_no}行格式错误：{raw[:80]}")
        timestamp, text = match.groups()
        occurrence[timestamp] += 1
        parsed.append({
            "key": (timestamp, occurrence[timestamp]),
            "timestamp": timestamp,
            "text": text,
        })
    return parsed


def _old_rows() -> dict[int, dict]:
    result = {}
    for raw in OLD_EXPORT.read_text(encoding="utf-8").splitlines():
        parts = raw.split(" | ")
        if len(parts) <= 11 or REMOTE_BATCH_FRAGMENT not in parts[1]:
            continue
        try:
            index = int(parts[10])
        except ValueError:
            continue
        if index in EXPECTED_INDEXES:
            result[index] = {
                "title": parts[9],
                "source": parts[4],
                "uRange": parts[5],
                "content": parts[6].replace("<br>", "\n"),
            }
    if set(result) != set(EXPECTED_INDEXES):
        raise LegacyError("本地旧导出缺少武汉9条原始字幕证据")
    return result


def _diff_summary(old_content: str, final_content: str) -> dict:
    old = _parse_lines(old_content)
    final = _parse_lines(final_content)
    old_by_key = {tuple(item["key"]): item["text"] for item in old}
    final_by_key = {tuple(item["key"]): item["text"] for item in final}
    common = set(old_by_key) & set(final_by_key)
    return {
        "oldLines": len(old),
        "finalLines": len(final),
        "deletedTimestampLines": len(set(old_by_key) - set(final_by_key)),
        "newTimestampLines": len(set(final_by_key) - set(old_by_key)),
        "textChangedAtSameTimestamp": sum(
            old_by_key[key] != final_by_key[key] for key in common),
        "unchanged": sum(old_by_key[key] == final_by_key[key] for key in common),
        "finalStart": final[0]["timestamp"] if final else None,
        "finalEnd": final[-1]["timestamp"] if final else None,
    }


def _validate_remote(rows: list[dict]) -> tuple[list[dict], dict[int, dict]]:
    if len(rows) != 34:
        raise LegacyError(f"飞书武汉旧批次应为34条，实际{len(rows)}条")
    status_counts = Counter(row["status"] for row in rows)
    if dict(status_counts) != EXPECTED_STATUS_COUNTS:
        raise LegacyError(f"飞书状态不符合冻结条件：{dict(status_counts)}")
    selected = [row for row in rows if row["status"] == "选中"]
    indexes = tuple(sorted(int(row["index"]) for row in selected))
    if indexes != EXPECTED_INDEXES:
        raise LegacyError(f"飞书选中序号变化：{indexes}")
    old = _old_rows()
    summaries = {
        row["index"]: _diff_summary(old[row["index"]]["content"], row["content"])
        for row in selected
    }
    totals = {
        "finalLines": sum(item["finalLines"] for item in summaries.values()),
        "deletedTimestampLines": sum(
            item["deletedTimestampLines"] for item in summaries.values()),
        "textChangedAtSameTimestamp": sum(
            item["textChangedAtSameTimestamp"] for item in summaries.values()),
        "newTimestampLines": sum(
            item["newTimestampLines"] for item in summaries.values()),
    }
    expected = {
        "finalLines": EXPECTED_FINAL_LINES,
        "deletedTimestampLines": EXPECTED_DELETED_LINES,
        "textChangedAtSameTimestamp": EXPECTED_CHANGED_LINES,
        "newTimestampLines": 0,
    }
    if totals != expected:
        raise LegacyError(f"飞书终稿差异统计变化：{totals}，预期{expected}")
    return selected, summaries


def _snapshot_fingerprint(rows: list[dict]) -> str:
    return _sha(_snapshot_rows(rows))


def _validate_confirmed_title_refreeze(existing: dict, current_rows: list[dict]) -> dict:
    """只允许用户已确认的“删除标题分隔冒号”变更进入二次冻结。"""
    old_by_index = {int(row["index"]): row for row in existing.get("rows") or []}
    new_by_index = {int(row["index"]): row for row in _snapshot_rows(current_rows)}
    if set(old_by_index) != set(new_by_index):
        raise LegacyError("二次冻结的飞书记录序号集合发生变化")
    changed = []
    immutable_fields = (
        "recordId", "batch", "coreViewpoint", "source", "uRange",
        "content", "status", "account",
    )
    for index in sorted(old_by_index):
        old = old_by_index[index]
        new = new_by_index[index]
        invalid = [field for field in immutable_fields if old.get(field) != new.get(field)]
        if invalid:
            raise LegacyError(f"D{index} 除标题外字段发生变化：{invalid}")
        if old.get("title") == new.get("title"):
            continue
        expected = str(old.get("title") or "").replace("：", " ")
        if index == 31:
            expected = str(old.get("title") or "").replace("：", "")
        if str(new.get("title") or "") != expected:
            raise LegacyError(
                f"D{index} 标题变化不属于用户确认的删除冒号："
                f"{old.get('title')!r} → {new.get('title')!r}")
        changed.append(index)
    if tuple(changed) != CONFIRMED_TITLE_CHANGE_INDEXES:
        raise LegacyError(
            f"二次冻结标题变化序号为{tuple(changed)}，"
            f"预期{CONFIRMED_TITLE_CHANGE_INDEXES}")
    return {
        "approvedAt": "2026-08-27",
        "reason": "用户确认全量采用飞书当前无冒号标题",
        "changedTitleIndexes": changed,
        "otherFieldChanges": 0,
    }


def _assert_not_sealed() -> None:
    if SEAL_PATH.exists() and read_json(SEAL_PATH).get("sealed") is True:
        raise LegacyError("武汉遗留任务已经封存，只允许 verify")


def _apply_simplified_override(approved: list[dict]) -> dict:
    """只转换烧录计划；飞书冻结快照和310行原文保持原样。"""
    items = []
    total_changed_lines = 0
    total_changed_characters = 0
    for clip in approved:
        index = int(clip["index"])
        original_title = str(clip.get("title") or "")
        visual_title = "".join(TITLE_LAYOUTS[index][0])
        current_without_separator = re.sub(r"\s+", "", to_simplified(original_title))
        if current_without_separator != visual_title:
            raise LegacyError(
                f"D{index} 当前飞书无冒号标题不能还原固定两行布局："
                f"{original_title!r} != {visual_title!r}")
        # 飞书用空格表达两行分隔；画面以换行表达，因此渲染标题本体不保留该空格。
        clip["title"] = visual_title
        changed_lines = 0
        changed_characters = 0
        for subtitle in clip.get("approvedSubtitles") or []:
            original = str(subtitle.get("text") or "")
            simplified = to_simplified(original)
            subtitle["text"] = simplified
            if simplified != original:
                changed_lines += 1
                changed_characters += (
                    sum(left != right for left, right in zip(original, simplified))
                    + abs(len(original) - len(simplified))
                )
        if clip["title"] != original_title:
            changed_characters += (
                sum(left != right for left, right in zip(original_title, clip["title"]))
                + abs(len(original_title) - len(clip["title"]))
            )
        total_changed_lines += changed_lines
        total_changed_characters += changed_characters
        items.append({
            "index": index,
            "changedSubtitleLines": changed_lines,
            "changedCharacters": changed_characters,
        })
    residual = [
        f"D{clip['index']}:{subtitle['text']}"
        for clip in approved
        for subtitle in (clip.get("approvedSubtitles") or [])
        if str(subtitle.get("text") or "") != to_simplified(subtitle.get("text") or "")
    ]
    if residual:
        raise LegacyError(f"简体转换后仍有可转换繁体字：{residual[:3]}")
    return {
        "policy": "user-approved-t2s-burn-layer-only-20260827",
        "frozenFeishuUnchanged": True,
        "changedSubtitleLines": total_changed_lines,
        "changedCharacters": total_changed_characters,
        "residualConvertibleTraditionalLines": 0,
        "items": items,
    }


def _write_manifest(*, stage: str, artifacts: dict) -> None:
    JOB_DIR.mkdir(parents=True, exist_ok=True)
    manifest_path = JOB_DIR / "manifest.json"
    if not manifest_path.exists():
        write_json(manifest_path, {
            "batchId": JOB_ID,
            "sourcePath": str(MASTER),
            "stage": stage,
            "status": "ok",
            "artifacts": artifacts,
            "error": None,
            "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "legacyOneOff": True,
        })
    else:
        update_manifest(JOB_ID, stage=stage, status="ok", artifacts=artifacts)


def _render_runbook(selected: list[dict], summaries: dict[int, dict], fp: str) -> str:
    lines = [
        "# 武汉9条遗留选题补录执行文档", "",
        "> 一次性冻结文档。未来批次不得复用本流程。", "",
        f"- 飞书旧批次：`{REMOTE_BATCH_FRAGMENT}`",
        f"- 本地任务：`{JOB_ID}`",
        "- 状态：34条 / 9条选中 / 25条弃选 / 0条待选",
        f"- 飞书终稿指纹：`{fp}`",
        f"- 冻结时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        "- 终稿统计：310行；删除110行；同时间戳改字139行；新增时间戳0行", "",
        "## 硬性规则", "",
        "1. `内容`列是字幕唯一真源；不以新ASR、旧导出或本地稿覆盖。",
        "2. 同时间戳改字保留音频并烧录飞书文字；删整行同步删除音视频。",
        "3. 行内删词只有在真实字级时间轴唯一对齐时才剪；歧义必须停止。",
        "4. 不生成高光、不做封面、不写回飞书；只压缩超过1.2秒的纯静音。",
        "5. 文档冻结后飞书指纹变化即停止，必须重新冻结。", "",
        "6. 冻结文档保存飞书原文；经用户最终批准，烧录层按补充计划统一转为简体字。", "",
        "## 逐条终稿", "",
    ]
    for row in selected:
        index = int(row["index"])
        summary = summaries[index]
        lines.extend([
            f"### D{index}｜{TITLE_PREFIX_RE.sub('', row['title'])}", "",
            f"- 账号：{' / '.join(row['account'])}",
            f"- 来源定位：{row['source']}",
            f"- 历史U范围：{row['uRange']}",
            f"- 终稿范围：{summary['finalStart']}–{summary['finalEnd']}",
            f"- 差异：旧{summary['oldLines']}行 → 终稿{summary['finalLines']}行；"
            f"删{summary['deletedTimestampLines']}行；改字{summary['textChangedAtSameTimestamp']}行", "",
            "```text",
            row["content"].rstrip(),
            "```", "",
        ])
    lines.extend([
        "## 验收顺序", "",
        "1. 先生成并验收 D12、D22、D31。",
        "2. 样片通过后烧录全部9条。",
        "3. 最终仅交付9条视频和审计报告，不生成封面。", "",
    ])
    return "\n".join(lines)


def command_snapshot() -> None:
    _assert_not_sealed()
    first = _fetch_remote_rows()
    selected, summaries = _validate_remote(first)
    second = _fetch_remote_rows()
    _validate_remote(second)
    first_fp = _snapshot_fingerprint(first)
    second_fp = _snapshot_fingerprint(second)
    if first_fp != second_fp:
        raise LegacyError("飞书在两次只读期间发生变化，拒绝冻结")
    payload = {
        "version": 1,
        "jobId": JOB_ID,
        "remoteBatchFragment": REMOTE_BATCH_FRAGMENT,
        "capturedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "fingerprint": first_fp,
        "statusCounts": EXPECTED_STATUS_COUNTS,
        "selectedIndexes": list(EXPECTED_INDEXES),
        "rows": first,
        "diffSummary": {str(k): v for k, v in summaries.items()},
    }
    title_refreeze = None
    if SNAPSHOT_PATH.exists():
        existing = read_json(SNAPSHOT_PATH)
        if existing.get("fingerprint") != first_fp:
            title_refreeze = _validate_confirmed_title_refreeze(existing, first)
            title_refreeze.update({
                "previousFingerprint": existing.get("fingerprint"),
                "currentFingerprint": first_fp,
            })
            payload["titleRefreeze"] = title_refreeze
            if PRE_TITLE_SNAPSHOT_PATH.exists():
                archived = read_json(PRE_TITLE_SNAPSHOT_PATH)
                if archived.get("fingerprint") != existing.get("fingerprint"):
                    raise LegacyError("标题换版前归档快照已存在且指纹不符")
            else:
                write_json(PRE_TITLE_SNAPSHOT_PATH, existing)
            write_json(SNAPSHOT_PATH, payload)
    else:
        write_json(SNAPSHOT_PATH, payload)
    runbook = _render_runbook(selected, summaries, first_fp)
    if RUNBOOK_PATH.exists():
        if f"`{first_fp}`" not in RUNBOOK_PATH.read_text(encoding="utf-8"):
            if title_refreeze is None:
                raise LegacyError("现有执行文档指纹不同，拒绝覆盖")
            if not PRE_TITLE_RUNBOOK_PATH.exists():
                shutil.copy2(RUNBOOK_PATH, PRE_TITLE_RUNBOOK_PATH)
            atomic_write(RUNBOOK_PATH, runbook)
    else:
        atomic_write(RUNBOOK_PATH, runbook)
    current_stage = (
        read_manifest(JOB_ID).get("stage", "created")
        if (JOB_DIR / "manifest.json").exists() else "created"
    )
    _write_manifest(stage=current_stage, artifacts={
        "legacyFeishuSnapshot": SNAPSHOT_PATH.name,
        "legacyFeishuFingerprint": first_fp,
        "legacyRunbook": str(RUNBOOK_PATH.relative_to(ROOT)),
        "legacyPreTitleSnapshot": (
            PRE_TITLE_SNAPSHOT_PATH.name if PRE_TITLE_SNAPSHOT_PATH.exists() else None),
        "legacyPreTitleRunbook": (
            str(PRE_TITLE_RUNBOOK_PATH.relative_to(ROOT))
            if PRE_TITLE_RUNBOOK_PATH.exists() else None),
        "legacySelected": len(selected),
    })
    print(f"[冻结完成] 飞书34条/选中9条/终稿310行，指纹 {first_fp}")
    print(f"[执行文档] {RUNBOOK_PATH}")


def _verify_master(path: Path) -> dict:
    probe = _probe(path)
    duration_ms = round(float(probe["format"]["duration"]) * 1000)
    if abs(duration_ms - EXPECTED_MASTER_DURATION_MS) > 100:
        raise LegacyError(
            f"母片时长 {duration_ms}ms，偏离预期 {EXPECTED_MASTER_DURATION_MS}ms 超过100ms")
    streams = {item["codec_type"]: item for item in probe.get("streams", [])}
    video, audio = streams.get("video", {}), streams.get("audio", {})
    expected_video = {
        "codec_name": "hevc", "profile": "Main 10", "pix_fmt": "yuv420p10le",
        "width": 2160, "height": 3840, "r_frame_rate": "30/1",
    }
    for key, expected in expected_video.items():
        if video.get(key) != expected:
            raise LegacyError(f"母片视频规格错误：{key}={video.get(key)}，预期{expected}")
    try:
        average_fps = float(Fraction(str(video.get("avg_frame_rate"))))
    except (ValueError, ZeroDivisionError):
        raise LegacyError(
            f"母片平均帧率无法解析：{video.get('avg_frame_rate')}") from None
    if abs(average_fps - 30.0) > 0.001:
        raise LegacyError(
            f"母片平均帧率 {average_fps:.6f}fps，偏离30fps超过0.001fps")
    if (audio.get("codec_name"), audio.get("sample_rate"), audio.get("channels")) != (
            "aac", "44100", 2):
        raise LegacyError("母片音频规格不是 AAC/44100Hz/双声道")
    return probe


def _concat(parts: tuple[Path, ...] | list[Path], output: Path, list_path: Path) -> None:
    list_path.parent.mkdir(parents=True, exist_ok=True)
    list_path.write_text(
        "".join(f"file '{str(path).replace(chr(92), '/')}'\n" for path in parts),
        encoding="utf-8",
    )
    _run([
        str(FFMPEG_BIN), "-y", "-f", "concat", "-safe", "0", "-i", str(list_path),
        "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-movflags", "+faststart",
        str(output),
    ])


def command_master() -> None:
    _assert_not_sealed()
    if not SNAPSHOT_PATH.exists() or not RUNBOOK_PATH.exists():
        raise LegacyError("必须先完成 snapshot 和执行文档，才能合成母片")
    for source in SOURCES:
        if not source.exists():
            raise LegacyError(f"缺少源素材：{source}")
    MASTER.parent.mkdir(parents=True, exist_ok=True)
    probes = [_probe(path) for path in SOURCES]
    if MASTER.exists():
        master_probe = _verify_master(MASTER)
    else:
        try:
            _concat(SOURCES, MASTER, JOB_DIR / "wuhan-master.ffconcat")
            master_probe = _verify_master(MASTER)
        except Exception as direct_error:
            MASTER.unlink(missing_ok=True)
            remux_dir = JOB_DIR / "master-remux"
            remux_dir.mkdir(parents=True, exist_ok=True)
            remuxed = []
            for position, source in enumerate(SOURCES, 1):
                target = remux_dir / f"part-{position:02d}.mp4"
                _run([
                    str(FFMPEG_BIN), "-y", "-i", str(source), "-map", "0:v:0", "-map", "0:a:0",
                    "-c", "copy", "-video_track_timescale", "15360", str(target),
                ])
                remuxed.append(target)
            try:
                _concat(remuxed, MASTER, JOB_DIR / "wuhan-master-remux.ffconcat")
                master_probe = _verify_master(MASTER)
            except Exception as remux_error:
                raise LegacyError(
                    f"直接无损合并失败：{direct_error}\n统一时间基重封装后仍失败：{remux_error}\n"
                    "已停止；禁止静默重新编码。") from None
    cumulative_ms = 0
    source_rows = []
    for source, probe in zip(SOURCES, probes):
        duration_ms = round(float(probe["format"]["duration"]) * 1000)
        source_rows.append({
            "file": str(source), "name": source.name,
            "sizeBytes": source.stat().st_size,
            "lastModifiedNs": source.stat().st_mtime_ns,
            "startMs": cumulative_ms, "endMs": cumulative_ms + duration_ms,
            "durationMs": duration_ms,
            "streams": probe.get("streams", []),
        })
        cumulative_ms += duration_ms
    seams = [source_rows[0]["endMs"], source_rows[1]["endMs"]]
    for seam_ms in seams:
        _run([
            str(FFMPEG_BIN), "-v", "error", "-ss", f"{max(0, seam_ms - 1000) / 1000:.3f}",
            "-i", str(MASTER), "-t", "2", "-map", "0:v:0", "-map", "0:a:0",
            "-f", "null", "NUL",
        ], timeout=600)
    mapping = {
        "version": 1, "master": str(MASTER),
        "expectedDurationMs": EXPECTED_MASTER_DURATION_MS,
        "actualDurationMs": round(float(master_probe["format"]["duration"]) * 1000),
        "sources": source_rows, "seamsMs": seams,
    }
    mapping["fingerprint"] = _sha(mapping)
    write_json(MASTER_MAP, mapping)
    _write_manifest(stage=read_manifest(JOB_ID).get("stage", "created"), artifacts={
        "legacyMaster": str(MASTER.relative_to(ROOT)),
        "legacyMasterMap": str(MASTER_MAP.relative_to(ROOT)),
        "legacyMasterFingerprint": mapping["fingerprint"],
    })
    print(f"[母片完成] {MASTER} / {mapping['actualDurationMs']}ms / 接缝解码通过")


def _to_seconds(value: str) -> int:
    parts = [int(part) for part in value.split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    raise LegacyError(f"非法时间：{value}")


def _source_range(value: str) -> tuple[int, int]:
    match = SOURCE_RE.search(str(value))
    if not match:
        raise LegacyError(f"无法解析来源范围：{value}")
    return _to_seconds(match.group(1)), _to_seconds(match.group(2))


def _assert_live_snapshot() -> dict:
    frozen = read_json(SNAPSHOT_PATH)
    current = _fetch_remote_rows()
    _validate_remote(current)
    current_fp = _snapshot_fingerprint(current)
    if current_fp != frozen.get("fingerprint"):
        raise LegacyError("飞书当前内容与冻结文档不同，拒绝继续")
    return frozen


def _base_plan(selected: list[dict], utterances: list[dict]) -> list[dict]:
    plan = []
    for row in selected:
        index = int(row["index"])
        start_sec, end_sec = _source_range(row["source"])
        candidates = [position for position, utterance in enumerate(utterances)
                      if start_sec <= int(utterance["start_time"]) // 1000 <= end_sec]
        if not candidates:
            raise LegacyError(f"D{index} 来源范围内没有新转录句子")
        plan.append({
            "index": index,
            "title": row["title"],
            "titleLines": [TITLE_PREFIX_RE.sub("", row["title"])],
            "coreViewpoint": row.get("coreViewpoint", ""),
            "account": row["account"],
            "keywords": [],
            "startUtteranceIndex": candidates[0],
            "endUtteranceIndex": candidates[-1],
            "hook": None,
            "selectionAudit": {"selectionReason": "武汉遗留飞书人工终稿迁移"},
            "titleAudit": {"reason": "沿用飞书人工终稿标题"},
        })
    return plan


def _match_chars(value: str) -> list[str]:
    normalized = to_simplified(unicodedata.normalize("NFKC", str(value or ""))).lower()
    return [char for char in normalized if not is_punct(char)]


def _real_timed_characters(utterances: list[dict], *, start_ms: int,
                           end_ms: int) -> list[dict]:
    result = []
    for utterance in utterances:
        if int(utterance["end_time"]) <= start_ms:
            continue
        if int(utterance["start_time"]) >= end_ms:
            break
        for word in utterance.get("words") or []:
            word_start, word_end = int(word["start_time"]), int(word["end_time"])
            if word_end <= start_ms or word_start >= end_ms:
                continue
            characters = [char for char in str(word.get("text") or "")
                          if not is_punct(char)]
            if not characters or word_end <= word_start:
                continue
            width = (word_end - word_start) / len(characters)
            for position, character in enumerate(characters):
                result.append({
                    "text": character,
                    "start_time": round(word_start + width * position),
                    "end_time": round(word_start + width * (position + 1)),
                })
    return result


def _normalized_actual(characters: list[dict]) -> tuple[list[str], list[int]]:
    normalized, refs = [], []
    for index, item in enumerate(characters):
        for char in _match_chars(item["text"]):
            normalized.append(char)
            refs.append(index)
    return normalized, refs


def _map_boundary(opcodes: list[tuple], old_position: int, *,
                  actual_length: int) -> int:
    for _tag, actual_start, actual_end, old_start, old_end in opcodes:
        if old_position < old_start:
            return actual_start
        if old_start <= old_position <= old_end:
            if old_end == old_start:
                return actual_start
            fraction = (old_position - old_start) / (old_end - old_start)
            return round(actual_start + fraction * (actual_end - actual_start))
    return actual_length


def _local_line_span(actual: list[dict], old_text: str, *, declared_second: int,
                     next_second: int, minimum_index: int) -> tuple[int, int, float, int]:
    target = _match_chars(old_text)
    if not target:
        raise LegacyError("旧字幕行只包含标点，无法做局部字级映射")
    earliest = declared_second * 1000 - 500
    latest_start = declared_second * 1000 + 1800
    latest_end = max(next_second * 1000 + 1800, latest_start + 500)
    min_length = max(1, len(target) // 2)
    max_length = len(target) * 2 + 6
    scored = []
    for start in range(minimum_index, len(actual)):
        start_ms = int(actual[start]["start_time"])
        if start_ms < earliest:
            continue
        if start_ms > latest_start:
            break
        for end in range(start + min_length,
                         min(len(actual), start + max_length) + 1):
            if int(actual[end - 1]["end_time"]) > latest_end:
                break
            candidate = "".join(item["text"] for item in actual[start:end])
            similarity = SequenceMatcher(
                None, _match_chars(candidate), target, autojunk=False).ratio()
            delta_ms = start_ms - declared_second * 1000
            length_penalty = abs((end - start) - len(target)) / max(len(target), 1)
            score = similarity - min(abs(delta_ms) / 3000, 1) * 0.12 - length_penalty * 0.04
            scored.append((score, similarity, start, end, delta_ms))
    if not scored:
        raise LegacyError("局部时间窗内没有连续真实字级候选")
    scored.sort(reverse=True)
    best = scored[0]
    best_start_ms = int(actual[best[2]]["start_time"])
    best_end_ms = int(actual[best[3] - 1]["end_time"])
    alternatives = [item for item in scored[1:]
                    if (int(actual[item[3] - 1]["end_time"]) < best_start_ms - 100
                        or int(actual[item[2]]["start_time"]) > best_end_ms + 100)]
    if alternatives and best[0] - alternatives[0][0] < 0.015:
        raise LegacyError(
            f"局部时间窗存在多个近似候选：{best[0]:.3f}/{alternatives[0][0]:.3f}")
    return best[2], best[3], best[1], best[4]


def _legacy_line_timeline(selected: list[dict], source_utterances: list[dict]
                          ) -> tuple[list[dict], list[dict], dict]:
    """把旧表逐行边界唯一映射到新ASR真实字级时间，保留110行删除证据。"""
    old_rows = _old_rows()
    timeline, plan, audits = [], [], []
    for row in selected:
        index = int(row["index"])
        source_start, source_end = _source_range(row["source"])
        old_lines = _parse_lines(old_rows[index]["content"])
        final_lines = _parse_lines(row["content"])
        final_keys = {tuple(item["key"]) for item in final_lines}
        final_start_second = _to_seconds(final_lines[0]["timestamp"])
        final_end_second = _to_seconds(final_lines[-1]["timestamp"])
        actual = _real_timed_characters(
            source_utterances, start_ms=source_start * 1000,
            end_ms=(source_end + 1) * 1000)
        if not actual:
            raise LegacyError(f"D{index} 来源范围没有真实字级时间")
        actual_norm, actual_refs = _normalized_actual(actual)
        old_norm, boundaries = [], [0]
        for old_line in old_lines:
            old_norm.extend(_match_chars(old_line["text"]))
            boundaries.append(len(old_norm))
        matcher = SequenceMatcher(None, actual_norm, old_norm, autojunk=False)
        opcodes = matcher.get_opcodes()
        mapped_norm = [
            _map_boundary(opcodes, boundary, actual_length=len(actual_norm))
            for boundary in boundaries
        ]
        if mapped_norm != sorted(mapped_norm):
            raise LegacyError(f"D{index} 旧逐行边界映射不单调")

        clip_start = len(timeline)
        line_audits, unmapped_deleted, previous_char_end = [], [], 0
        for line_position, old_line in enumerate(old_lines):
            norm_start, norm_end = mapped_norm[line_position:line_position + 2]
            declared_second = _to_seconds(old_line["timestamp"])
            next_second = (_to_seconds(old_lines[line_position + 1]["timestamp"])
                           if line_position + 1 < len(old_lines) else source_end)
            if norm_end <= norm_start or norm_start >= len(actual_refs):
                if tuple(old_line["key"]) not in final_keys:
                    unmapped_deleted.append({
                        "timestamp": old_line["timestamp"],
                        "oldText": old_line["text"],
                        "reason": "飞书已删除的重复/幻觉行没有独立真实字级区间；不切媒体",
                    })
                    continue
                try:
                    char_start, char_end, _similarity, _delta_ms = _local_line_span(
                        actual, old_line["text"], declared_second=declared_second,
                        next_second=next_second, minimum_index=previous_char_end)
                except LegacyError as error:
                    raise LegacyError(
                        f"D{index} {old_line['timestamp']} 无法映射到真实字级区间："
                        f"{error}") from None
            else:
                char_start = actual_refs[norm_start]
                char_end = actual_refs[min(norm_end - 1, len(actual_refs) - 1)] + 1
            char_start = max(char_start, previous_char_end)
            if char_end <= char_start:
                if tuple(old_line["key"]) not in final_keys:
                    unmapped_deleted.append({
                        "timestamp": old_line["timestamp"],
                        "oldText": old_line["text"],
                        "reason": "飞书已删除的重复/幻觉行没有独立真实字级区间；不切媒体",
                    })
                    continue
                try:
                    char_start, char_end, _similarity, _delta_ms = _local_line_span(
                        actual, old_line["text"], declared_second=declared_second,
                        next_second=next_second, minimum_index=previous_char_end)
                except LegacyError as error:
                    raise LegacyError(
                        f"D{index} {old_line['timestamp']} 映射后没有唯一字符区间："
                        f"{error}") from None
            words = [dict(item) for item in actual[char_start:char_end]]
            delta_ms = int(words[0]["start_time"]) - declared_second * 1000
            actual_text = "".join(word["text"] for word in words)
            similarity = SequenceMatcher(
                None, _match_chars(actual_text), _match_chars(old_line["text"]),
                autojunk=False).ratio()
            inside_final_window = (
                final_start_second <= declared_second <= final_end_second)
            needs_local = (inside_final_window and (
                abs(delta_ms) > 2500
                or (len(_match_chars(old_line["text"])) >= 4 and similarity < 0.18)
            ))
            if needs_local:
                try:
                    char_start, char_end, similarity, delta_ms = _local_line_span(
                        actual, old_line["text"], declared_second=declared_second,
                        next_second=next_second, minimum_index=previous_char_end)
                except LegacyError as error:
                    raise LegacyError(
                        f"D{index} {old_line['timestamp']} 无法唯一局部对齐：{error}") from None
                words = [dict(item) for item in actual[char_start:char_end]]
                actual_text = "".join(word["text"] for word in words)
            if inside_final_window and abs(delta_ms) > 2500:
                raise LegacyError(
                    f"D{index} {old_line['timestamp']} 真实字词起点偏移{delta_ms}ms，"
                    "超出唯一定位窗口")
            if (inside_final_window and len(_match_chars(old_line["text"])) >= 4
                    and similarity < 0.18):
                raise LegacyError(
                    f"D{index} {old_line['timestamp']} 文字相似度{similarity:.3f}，"
                    "无法证明唯一映射")
            previous_char_end = char_end
            timeline.append({
                "start_time": int(words[0]["start_time"]),
                "end_time": int(words[-1]["end_time"]),
                "text": actual_text,
                "words": words,
                "emotion": "NEUTRAL",
                "has_applause": False,
                "has_laughter": False,
                "has_music": False,
                "legacySourceSecond": declared_second,
                "legacyOccurrence": int(old_line["key"][1]),
                "legacyTimestamp": old_line["timestamp"],
                "legacyBaselineText": old_line["text"],
            })
            line_audits.append({
                "timestamp": old_line["timestamp"],
                "declaredSecond": declared_second,
                "actualStartMs": int(words[0]["start_time"]),
                "actualEndMs": int(words[-1]["end_time"]),
                "startDeltaMs": delta_ms,
                "similarity": round(similarity, 6),
                "boundaryOnly": not inside_final_window,
                "oldText": old_line["text"],
                "asrText": actual_text,
            })
        clip_end = len(timeline) - 1
        base = _base_plan([row], timeline)[0]
        base["startUtteranceIndex"] = clip_start
        base["endUtteranceIndex"] = clip_end
        plan.append(base)
        audits.append({
            "index": index,
            "oldLines": len(old_lines),
            "mappedLines": len(line_audits),
            "unmappedDeletedLines": unmapped_deleted,
            "globalSimilarity": round(matcher.ratio(), 6),
            "maxAbsStartDeltaMs": max(abs(item["startDeltaMs"])
                                      for item in line_audits),
            "lines": line_audits,
        })
    return timeline, plan, {
        "version": 1,
        "method": "old-line-sequence-to-sensevoice-real-word-timeline",
        "items": audits,
        "utterances": len(timeline),
    }


def command_align() -> None:
    _assert_not_sealed()
    if not MASTER.exists() or not MASTER_MAP.exists():
        raise LegacyError("必须先完成 master")
    frozen = _assert_live_snapshot()
    semantic_path = JOB_DIR / "semantic-source.json"
    if not semantic_path.exists():
        raise LegacyError(
            "缺少 semantic-source.json。请先用恢复后的 SenseVoice 环境对母片执行转录。")
    source = read_json(semantic_path)
    utterances = source["result"]["utterances"]
    if source["result"].get("wordTimestampProvenance") != (
            "sensevoice-output-timestamp-v1"):
        raise LegacyError("新转录未标记为SenseVoice真实字级时间戳，拒绝对齐")
    if not utterances or any(not item.get("words") for item in utterances):
        raise LegacyError("新转录缺少真实字级时间戳，拒绝对齐")
    rows = frozen["rows"]
    selected = [copy.deepcopy(row) for row in rows if row["status"] == "选中"]
    legacy_utterances, base_plan, alignment_audit = _legacy_line_timeline(
        selected, utterances)
    write_json(JOB_DIR / "semantic-legacy-timeline.json", {
        "result": {
            "utterances": legacy_utterances,
            "wordTimestampProvenance": "sensevoice-output-timestamp-v1",
        }
    })
    write_json(JOB_DIR / "legacy-timeline-alignment-report.json", alignment_audit)
    write_json(JOB_DIR / "semantic-plan.json", base_plan)
    write_json(JOB_DIR / "feishu-rows.json", {"batchId": JOB_ID, "rows": selected})
    approved, report = compile_approved_plan(
        JOB_ID, selected, base_plan, legacy_utterances,
        require_record_id=True, allow_pending=False,
    )
    for item in approved:
        item["hook"] = None
        item["keywords"] = []
        # D12 的两行标题长度差异很大；两行分别放大到画布 80% 后，
        # 必须把标题块整体上移，才能同时满足真实宽度和顶部安全区闸门。
        subtitles = dict(item.get("subtitles") or {})
        subtitles.update({
            "titleMarginV": 50,
            "titleLineGap": 18,
            "preserveCaptionPunctuation": True,
        })
        item["subtitles"] = subtitles
    simplified_audit = _apply_simplified_override(approved)
    approved_fp = plan_fingerprint(approved)
    simplified_audit.update({
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "legacyFeishuFingerprint": frozen["fingerprint"],
        "approvedPlanFingerprint": approved_fp,
        "approvalSource": "用户确认样片基本无问题，并要求全量烧录统一使用简体字",
    })
    write_json(SIMPLIFIED_OVERRIDE_PATH, simplified_audit)
    report.update({
        "generatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "legacyFeishuFingerprint": frozen["fingerprint"],
        "approvedPlanFingerprint": approved_fp,
        "legacyOneOff": True,
        "requiredSampleIndexes": [12, 22, 31],
        "simplifiedChineseOverride": {
            "policy": simplified_audit["policy"],
            "changedSubtitleLines": simplified_audit["changedSubtitleLines"],
            "changedCharacters": simplified_audit["changedCharacters"],
            "residualConvertibleTraditionalLines": 0,
        },
    })
    write_json(JOB_DIR / "feishu-approved-snapshot.json", {
        "batchId": JOB_ID, "fingerprint": frozen["fingerprint"], "rows": selected,
    })
    write_json(JOB_DIR / "subtitle-readback-report.json", report)
    write_json(JOB_DIR / "subtitle-approved-plan.json", approved)
    _write_manifest(stage="subtitle_approved", artifacts={
        "plan": "semantic-plan.json",
        "feishuRows": "feishu-rows.json",
        "feishuApprovedSnapshot": "feishu-approved-snapshot.json",
        "subtitleReadbackReport": "subtitle-readback-report.json",
        "subtitleApprovedPlan": "subtitle-approved-plan.json",
        "subtitleApprovedPlanFingerprint": approved_fp,
        "legacyTimeline": "semantic-legacy-timeline.json",
        "legacyTimelineAlignmentReport": "legacy-timeline-alignment-report.json",
        "simplifiedChineseOverride": SIMPLIFIED_OVERRIDE_PATH.name,
        "fullRenderAddendum": str(FULL_RENDER_ADDENDUM_PATH.relative_to(ROOT)),
        "selected": len(approved),
        "legacyOneOff": True,
    })
    prepare_task(JOB_ID)
    proposals = {
        "version": 1, "batchId": JOB_ID,
        "approvedPlanFingerprint": approved_fp,
        "items": [{
            "index": index,
            "lines": TITLE_LAYOUTS[index][0],
            "highlightPhrase": TITLE_LAYOUTS[index][1],
            "reason": "按已冻结的武汉遗留批次标题布局执行",
        } for index in EXPECTED_INDEXES],
    }
    write_json(JOB_DIR / "title-layout-proposals.json", proposals)
    apply_proposals(JOB_ID, dry_run=True)
    apply_proposals(JOB_ID)
    print(f"[对齐完成] 9条终稿 → layout_ready，批准计划指纹 {approved_fp}")


def command_verify() -> None:
    issues = []
    if not SNAPSHOT_PATH.exists() or not RUNBOOK_PATH.exists():
        issues.append("缺少飞书冻结快照或执行文档")
    else:
        frozen = read_json(SNAPSHOT_PATH)
        if f"`{frozen.get('fingerprint')}`" not in RUNBOOK_PATH.read_text(encoding="utf-8"):
            issues.append("执行文档与冻结快照指纹不一致")
    if not MASTER.exists() or not MASTER_MAP.exists():
        issues.append("缺少母片或来源映射")
    else:
        try:
            _verify_master(MASTER)
        except Exception as error:
            issues.append(str(error))
    manifest = read_manifest(JOB_ID) if (JOB_DIR / "manifest.json").exists() else None
    if manifest and manifest.get("stage") in {"subtitle_approved", "layout_ready", "rendered"}:
        for name in ("subtitle-approved-plan.json", "subtitle-readback-report.json"):
            if not (JOB_DIR / name).exists():
                issues.append(f"缺少{name}")
        if not SIMPLIFIED_OVERRIDE_PATH.exists() or not FULL_RENDER_ADDENDUM_PATH.exists():
            issues.append("缺少简体字覆盖审计或全量烧录补充计划")
        else:
            approved = read_json(JOB_DIR / "subtitle-approved-plan.json")
            residual = [
                int(clip["index"])
                for clip in approved
                if str(clip.get("title") or "") != to_simplified(clip.get("title") or "")
                or any(
                    str(line.get("text") or "") != to_simplified(line.get("text") or "")
                    for line in (clip.get("approvedSubtitles") or [])
                )
            ]
            override = read_json(SIMPLIFIED_OVERRIDE_PATH)
            if residual or override.get("residualConvertibleTraditionalLines") != 0:
                issues.append(f"烧录计划仍有可转换繁体字：{residual}")
    if issues:
        raise LegacyError("核验失败：\n- " + "\n- ".join(issues))
    print(f"[核验通过] stage={manifest.get('stage') if manifest else 'created'} / sealed={SEAL_PATH.exists()}")


def command_seal() -> None:
    _assert_not_sealed()
    command_verify()
    manifest = read_manifest(JOB_ID)
    if manifest.get("stage") != "rendered":
        raise LegacyError(f"只有9条正式烧录完成后才能封存，当前stage={manifest.get('stage')}")
    report_path = JOB_DIR / "render-report.json"
    if not report_path.exists():
        raise LegacyError("缺少正式录制报告")
    report = read_json(report_path)
    indexes = sorted(int(item["index"]) for item in report.get("rendered", []))
    if indexes != list(EXPECTED_INDEXES) or report.get("missing"):
        raise LegacyError(f"正式录制结果不是完整9条：{indexes}")
    forbidden = [path for path in JOB_DIR.rglob("*") if "cover" in path.name.lower()]
    if forbidden:
        raise LegacyError("发现封面产物，违反本批次不做封面的约束")
    payload = {
        "sealed": True,
        "sealedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "jobId": JOB_ID,
        "selectedIndexes": list(EXPECTED_INDEXES),
        "rendered": len(indexes),
        "feishuFingerprint": read_json(SNAPSHOT_PATH)["fingerprint"],
        "masterFingerprint": read_json(MASTER_MAP)["fingerprint"],
        "decision": "武汉9条遗留选题补录完成；工具封存，未来批次不得复用",
    }
    write_json(SEAL_PATH, payload)
    update_manifest(JOB_ID, artifacts={"legacySeal": SEAL_PATH.name})
    print("[已封存] 武汉9条遗留选题任务完成；今后只允许 verify")


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="武汉9条遗留选题一次性补录")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("snapshot", "master", "align", "verify", "seal"):
        subparsers.add_parser(name)
    args = parser.parse_args()
    commands = {
        "snapshot": command_snapshot,
        "master": command_master,
        "align": command_align,
        "verify": command_verify,
        "seal": command_seal,
    }
    commands[args.command]()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except LegacyError as error:
        print(f"❌ {error}")
        raise SystemExit(3)
