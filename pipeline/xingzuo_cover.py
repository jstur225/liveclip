# -*- coding: utf-8 -*-
"""Provider-neutral adapter for the external ``xingzuo-cover`` skill.

The skill owns creative rules and the paid-image runtime.  This module owns
only the liveclip contract: bounded Agent tasks, immutable production inputs,
technical finalization, and manifest transitions.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import socket
import time
from contextlib import contextmanager
from pathlib import Path

from PIL import Image

from . import config
from . import cover_design
from . import cover_layout_review as layout_review
from .core.job import advance_stage, job_dir, read_manifest, update_manifest
from .core.utils import atomic_write, read_json, write_json
from .ip_profiles import profile_from_manifest
from .publish_text_policy import (
    load_publish_lexicon,
    normalize_cover_item,
    record_job_policy_report,
)


CONTRACT_VERSION = 1
PROVIDER = "xingzuo-cover"
POLICY = {
    "provider": PROVIDER,
    "contractVersion": CONTRACT_VERSION,
    "enabled": True,
}

PLANNING_TASK_JSON = "cover-planning-task.json"
PLANNING_TASK_MD = "cover-planning-task.md"
PLANNING_PROPOSALS_JSON = "cover-planning-proposals.json"
CREATIVE_PLAN_JSON = "cover-creative-plan.json"
PRODUCTION_TASK_JSON = "cover-production-task.json"
PRODUCTION_TASK_MD = "cover-production-task.md"
PRODUCTION_STATE_JSON = "cover-production-state.json"
PRODUCTION_COMPLETE_JSON = "cover-production-complete.json"
LAYOUT_REVIEW_REQUIRED = "layout_review_required"

LAYOUTS = [
    "大字压顶", "巨字拆分", "科普问答", "清单风", "测评榜单",
    "种草推荐", "贴纸拼贴", "深底静谧", "田字压角", "镜像对字", "四角大字",
]
MAX_ATTEMPTS = 3
ROTATION_LOCK_STALE_SECONDS = 10 * 60
MANAGEMENT_PREFIX = re.compile(r"^D\d+\s*[｜|]\s*")
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MONTHLY_TOPIC = re.compile(r"(?:座|星座).*(?:\d{1,2}月|[一二三四五六七八九十]{1,3}月|月运|运势)")


class XingzuoCoverError(RuntimeError):
    """The xingzuo-cover task or output contract is invalid."""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _fingerprint(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_title(value: str, max_length: int = 80) -> str:
    cleaned = INVALID_FILENAME_CHARS.sub("_", str(value or "")).strip().rstrip(". ")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned[:max_length].rstrip(". ") or "未命名视频")


def _relative_job_path(directory: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(directory.resolve()).as_posix()
    except ValueError:
        raise XingzuoCoverError(f"封面产物越出批次目录：{path}") from None


def _resolve_job_path(directory: Path, raw: str) -> Path:
    value = Path(str(raw or ""))
    resolved = value.resolve() if value.is_absolute() else (directory / value).resolve()
    try:
        resolved.relative_to(directory.resolve())
    except ValueError:
        raise XingzuoCoverError(f"封面产物越出批次目录：{raw}") from None
    return resolved


def resolve_skill_dir() -> Path:
    path = config.XINGZUO_COVER_SKILL_DIR
    if path is None:
        raise XingzuoCoverError(
            "未配置 XINGZUO_COVER_SKILL_DIR，且 HERMES_HOME 不可用")
    path = Path(path).resolve()
    required = [
        path / "SKILL.md",
        path / "references" / "style-templates.md",
        path / "references" / "liveclip-contract.md",
        path / "references" / "iphone-source-profile.json",
        path / "scripts" / "export_provenance_jpeg.py",
        path / "scripts" / "import_reference_assets.py",
        path / "scripts" / "liveclip_cover_runtime.py",
    ]
    missing = [str(item) for item in required if not item.is_file()]
    if missing:
        raise XingzuoCoverError("xingzuo-cover 缺少运行文件：" + "、".join(missing))
    return path


def skill_snapshot(skill_dir: Path | None = None) -> dict:
    root = skill_dir or resolve_skill_dir()
    files = [
        root / "SKILL.md",
        root / "references" / "style-templates.md",
        root / "references" / "liveclip-contract.md",
        root / "references" / "iphone-source-profile.json",
        root / "scripts" / "export_provenance_jpeg.py",
        root / "scripts" / "import_reference_assets.py",
        root / "scripts" / "liveclip_cover_runtime.py",
    ]
    values = [{
        "path": item.relative_to(root).as_posix(),
        "sha256": _sha256(item),
        "sizeBytes": item.stat().st_size,
    } for item in files]
    return {
        "provider": PROVIDER,
        "contractVersion": CONTRACT_VERSION,
        "root": str(root),
        "files": values,
        "fingerprint": _fingerprint(values),
    }


def _rotation_dir() -> Path:
    if config.XINGZUO_COVER_STATE_DIR is None:
        raise XingzuoCoverError(
            "未配置 XINGZUO_COVER_STATE_DIR，且 HERMES_HOME 不可用")
    return Path(config.XINGZUO_COVER_STATE_DIR).resolve()


@contextmanager
def _rotation_lock(state_dir: Path):
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = state_dir / ".layout-rotation.lock"
    payload = {
        "pid": os.getpid(), "host": socket.gethostname(),
        "createdAt": _now(), "epoch": time.time(),
    }
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False)
            break
        except FileExistsError:
            try:
                existing = read_json(lock)
                age = time.time() - float(existing.get("epoch", 0))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                age = ROTATION_LOCK_STALE_SECONDS + 1
            if age <= ROTATION_LOCK_STALE_SECONDS:
                raise XingzuoCoverError("封面版式轮换正被另一执行者占用") from None
            try:
                lock.unlink()
            except FileNotFoundError:
                pass
    try:
        yield
    finally:
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


def _layout_allowed(layout: str, title: str, fixed_main: str = "") -> tuple[bool, str]:
    if layout == "巨字拆分" and MONTHLY_TOPIC.search(title):
        return False, "星座月运标题禁止巨字拆分"
    reason = layout_review.fixed_title_conflict(layout, fixed_main)
    return not reason, reason


def reserve_layouts(batch_id: str, items: list[dict]) -> dict[int, dict]:
    state_dir = _rotation_dir()
    state_path = state_dir / "layout-rotation.json"
    result: dict[int, dict] = {}
    with _rotation_lock(state_dir):
        state = read_json(state_path) if state_path.exists() else {
            "schemaVersion": 1, "nextSequence": 0, "reservations": {},
        }
        reservations = state.setdefault("reservations", {})
        sequence = int(state.get("nextSequence", 0))
        for item in sorted(items, key=lambda value: int(value["index"])):
            key = f"{batch_id}:{item['recordId']}"
            title = str(item.get("title") or "")
            fixed_main = str(item.get("fixedMainTitle") or "").strip()
            existing = reservations.get(key)
            if existing:
                if fixed_main and not _layout_allowed(existing["layout"], title, fixed_main)[0]:
                    raise XingzuoCoverError(f"D{item['index']} 固定主标题与旧版式分配冲突，请重新建立草案")
                result[int(item["index"])] = copy.deepcopy(existing)
                continue
            skipped = []
            while True:
                layout = LAYOUTS[sequence % len(LAYOUTS)]
                allowed, reason = _layout_allowed(layout, title, fixed_main)
                current_sequence = sequence
                sequence += 1
                if allowed:
                    break
                skipped.append({
                    "sequence": current_sequence, "layout": layout, "reason": reason,
                })
            reservation = {
                "key": key,
                "sequence": current_sequence,
                "layout": layout,
                "skipped": skipped,
                "reservedAt": _now(),
            }
            reservations[key] = reservation
            result[int(item["index"])] = copy.deepcopy(reservation)
        state["nextSequence"] = sequence
        state["updatedAt"] = _now()
        write_json(state_path, state)
    return result


def _image_runtime(skill: dict) -> dict:
    backend = config.COVER_IMAGE_BACKEND
    if backend == "codex":
        script = Path(__file__).with_name("codex_cover.py").resolve()
    elif backend == "fluxport":
        script = Path(skill["root"]) / "scripts" / "liveclip_cover_runtime.py"
    else:
        raise XingzuoCoverError("COVER_IMAGE_BACKEND 仅支持 codex 或 fluxport")
    return {"imageBackend": backend, "runtimeScript": str(script)}


def prepare_manual(draft_path: Path, *, apply: bool = False) -> dict:
    """Use the same persistent rotation and validation for batches outside a job."""
    draft_path = draft_path.resolve()
    directory = draft_path.parent
    production_path = directory / "task.json"
    state_path = directory / "state.json"
    if draft_path in {production_path, state_path}:
        raise XingzuoCoverError("请将手工草案存为独立文件，例如 cover-draft.json")
    if apply and (production_path.exists() or state_path.exists()):
        raise XingzuoCoverError("该目录已有生产文件，必须保留原任务并使用新目录")
    raw_items = read_json(draft_path)["items"]
    items = sorted(raw_items, key=lambda item: int(item["index"]))
    indexes = [int(item["index"]) for item in items]
    records = [str(item.get("recordId") or "").strip() for item in items]
    if not items or not all(records) or len(set(records)) != len(items) or len(set(indexes)) != len(items):
        raise XingzuoCoverError("手工计划必须有条目，且 index 和 recordId 不得重复或缺失")
    skill = skill_snapshot()
    batch_id = "manual-" + _fingerprint(os.path.normcase(str(directory)))[:24]
    reservations = reserve_layouts(batch_id, [
        {"index": index, "recordId": record, "title": item["videoTitle"],
         "fixedMainTitle": item.get("fixedMainTitle")}
        for item, index, record in zip(items, indexes, records)])
    reference = Path(skill["root"]) / "references" / "style-templates.md"
    assignments = [{
        "index": index, "recordId": record, "layoutReservation": reservations[index],
        "layoutSpec": layout_review.layout_spec(reference, reservations[index]["layout"]),
    } for index, record in zip(indexes, records)]
    _check_adjacency(assignments)
    if not apply:
        preview = {"batchId": batch_id, "items": assignments}
        if cover_design.enabled():
            preview["designBrief"] = cover_design.BRIEF
        return preview
    production_items = []
    for ordinal, (draft, assignment) in enumerate(zip(items, assignments), 1):
        layout = assignment["layoutReservation"]["layout"]
        if draft.get("layout") != layout:
            raise XingzuoCoverError(f"D{draft['index']} 手工草案须使用已分配版式 {layout}")
        item = {**draft, **assignment, **_production_paths(draft, ordinal)}
        item.update(cover_design.context(directory, item))
        cards = draft.get("informationCards")
        if not isinstance(cards, list) or any(
                not isinstance(card, dict) or not str(card.get("text") or "").strip() for card in cards):
            raise XingzuoCoverError(f"D{draft['index']} 必须填写 informationCards，零张时用空数组")
        item["prompt"] = layout_review.compose_prompt(item, str(draft.get("prompt") or ""))
        production_items.append(item)
    _review_plans(directory, production_items)
    production = {"schemaVersion": 1, "batchId": batch_id, "provider": PROVIDER,
                  "contractVersion": CONTRACT_VERSION, "layoutReviewVersion": layout_review.VERSION,
                  "mode": "standalone-manual", "skill": skill, "items": production_items,
                  **_image_runtime(skill)}
    state = {"schemaVersion": 1, "productionFingerprint": _fingerprint(production),
             "items": [{"index": item["index"], "status": "pending", "attempts": []}
                       for item in production_items]}
    write_json(production_path, production)
    write_json(state_path, state)
    return {"batchId": batch_id, "task": str(production_path), "state": str(state_path),
            "runtimeScript": production["runtimeScript"], "imageBackend": production["imageBackend"]}


def _check_adjacency(items: list[dict]) -> None:
    layouts = [item["layoutSpec"]["name"] for item in sorted(items, key=lambda item: int(item["index"]))]
    if any(left == right for left, right in zip(layouts, layouts[1:])):
        raise XingzuoCoverError("相邻条目重复使用同一正式版式，需重新安排批次顺序")


def _review_plans(directory: Path, items: list[dict]) -> None:
    for item in items:
        result = layout_review.review_prompt(directory, item, item["prompt"])
        if not result["passed"]:
            raise XingzuoCoverError(f"D{item['index']} 版式方案独立审核退回：{result['reason']}")


def _production_paths(item: dict, ordinal: int) -> dict:
    folder = Path("covers") / f"D{item['index']}"
    upload_name = f"{_safe_title(item['videoTitle'])}+IMG_{ordinal:04d}.JPG"
    return {"outputDir": folder.as_posix(), "masterPath": (folder / "master.png").as_posix(),
            "uploadPath": (folder / upload_name).as_posix(),
            "provenancePath": (folder / f"{upload_name}.provenance.json").as_posix(),
            "visualQaPath": (folder / "visual-qa.json").as_posix()}


def _approved_items(batch_id: str, manifest: dict) -> tuple[Path, list[dict]]:
    directory = job_dir(batch_id)
    path = directory / "subtitle-approved-plan.json"
    if not path.is_file():
        raise XingzuoCoverError("缺少 subtitle-approved-plan.json")
    items = read_json(path)
    if not isinstance(items, list) or not items:
        raise XingzuoCoverError("字幕批准计划必须是非空数组")
    orchestration = manifest.get("orchestration") or {}
    record_ids = orchestration.get("coverRecordIds", (orchestration.get("retest") or {}).get("coverRecordIds"))
    if record_ids is not None:
        wanted = set(record_ids)
        items = [item for item in items if item.get("recordId") in wanted]
        if not wanted or len(items) != len(wanted) or {item["recordId"] for item in items} != wanted:
            raise XingzuoCoverError("封面制作记录与字幕批准计划不匹配")
    return directory, items


def _content_evidence(item: dict) -> str:
    explicit = str(item.get("approvedContent") or item.get("content") or "").strip()
    if explicit:
        return explicit
    return "\n".join(
        str(line.get("text") or "").strip()
        for line in item.get("approvedSubtitles") or []
        if str(line.get("text") or "").strip()
    )


def _approved_reference_asset(item: dict) -> bool:
    qa = item.get("qa") if isinstance(item.get("qa"), dict) else {}
    return (
        item.get("status") == "approved"
        and qa.get("referenceReview") == "approved"
    )


def _catalog_path(manifest: dict) -> Path:
    profile = profile_from_manifest(manifest)
    configured = str(profile.get("coverCatalogPath") or "").strip()
    legacy_chen_catalog = "素材/老师写真照片封面素材/封面素材库/catalog.json"
    if (profile.get("id") == "chen-anyi"
            and configured.replace("\\", "/") == legacy_chen_catalog):
        configured = "素材/陈安逸老师素材/写真素材/封面素材库/catalog.json"
    # Compatibility for an IP snapshot created before catalog routing was
    # added.  The manifest is not rewritten; the profile id selects its own
    # known catalog and can never fall through to another teacher's assets.
    if not configured:
        configured = {
            "chen-anyi": "素材/陈安逸老师素材/写真素材/封面素材库/catalog.json",
            "honglian": "素材/红莲老师素材/catalog.json",
            "feiyi": "素材/菲一老师素材/catalog.json",
        }.get(str(profile.get("id") or ""), "")
    if not configured:
        raise XingzuoCoverError(f"{profile.get('name')} 未配置封面素材编目")
    raw = Path(configured)
    path = raw.resolve() if raw.is_absolute() else (config.ROOT / raw).resolve()
    try:
        path.relative_to(config.ROOT.resolve())
    except ValueError:
        raise XingzuoCoverError("封面素材编目路径越出项目目录") from None
    return path


def _catalog(path: Path | None = None) -> tuple[Path, dict, dict[str, dict]]:
    path = path or (config.ROOT / "素材" / "陈安逸老师素材" / "写真素材" /
                    "封面素材库" / "catalog.json")
    path = Path(path).resolve()
    if not path.is_file():
        raise XingzuoCoverError(f"缺少封面素材编目：{path}")
    payload = read_json(path)
    assets = payload.get("assets") if isinstance(payload, dict) else None
    if not isinstance(assets, list) or not assets:
        raise XingzuoCoverError("封面素材 catalog.json 没有 assets")
    by_id = {str(item.get("assetId") or ""): item for item in assets}
    if "" in by_id or len(by_id) != len(assets):
        raise XingzuoCoverError("封面素材 assetId 为空或重复")
    hashes = [str(item.get("sourceSha256") or "") for item in assets]
    if "" in hashes or len(set(hashes)) != len(hashes):
        raise XingzuoCoverError("封面素材 sourceSha256 为空或重复")
    if not any(_approved_reference_asset(item) for item in assets):
        raise XingzuoCoverError("封面素材没有已批准的参考图")
    return path, payload, by_id


def _cover_policy(manifest: dict) -> bool:
    policy = manifest.get("coverPipeline") or {}
    return (
        policy.get("enabled") is True
        and policy.get("provider") == PROVIDER
        and int(policy.get("contractVersion", 0)) == CONTRACT_VERSION
    )


def prepare_task(batch_id: str) -> dict:
    manifest = read_manifest(batch_id)
    if manifest.get("stage") != "rendered":
        raise XingzuoCoverError(
            f"封面规划要求 rendered，当前为 {manifest.get('stage')}")
    if not _cover_policy(manifest):
        raise XingzuoCoverError("该批次未启用 xingzuo-cover v1")
    directory, approved = _approved_items(batch_id, manifest)
    publish_lexicon = load_publish_lexicon()
    skill = skill_snapshot()
    retest = (manifest.get("orchestration") or {}).get("retest") or {}
    source_batch = retest.get("sourceBatchId")
    from .render_tasks import is_task
    profile_manifest = read_manifest(source_batch) if source_batch and not is_task(manifest) else manifest
    catalog_path, catalog, catalog_by_id = _catalog(_catalog_path(profile_manifest))
    approved_assets = [item for item in catalog["assets"]
                       if _approved_reference_asset(item)]
    task_items = []
    for item in approved:
        accounts = list(item.get("account") or [])
        if len(accounts) != 1:
            raise XingzuoCoverError(
                f"D{item.get('index')} 必须且只能有一个适用账号")
        record_id = str(item.get("recordId") or "").strip()
        if not record_id:
            raise XingzuoCoverError(f"D{item.get('index')} 缺少 recordId")
        task_items.append({
            "index": int(item["index"]),
            "recordId": record_id,
            "account": accounts[0],
            "title": str(item.get("title") or "").strip(),
            "coreViewpoint": str(item.get("coreViewpoint") or "").strip(),
            "approvedContent": _content_evidence(item),
            "auxiliaryAssets": list(item.get("coverAuxiliaryAssets") or []),
        })
        if item.get("fixedMainTitle"):
            task_items[-1]["fixedMainTitle"] = str(item["fixedMainTitle"]).strip()
    reservations = reserve_layouts(batch_id, task_items)
    for item in task_items:
        if cover_design.enabled():
            item["designReviewVersion"] = cover_design.VERSION
        item["layoutReservation"] = reservations[item["index"]]
        item["layoutSpec"] = layout_review.layout_spec(
            Path(skill["root"]) / "references" / "style-templates.md",
            item["layoutReservation"]["layout"])
    _check_adjacency(task_items)
    source_fp = _fingerprint({
        "items": task_items,
        "skill": skill["fingerprint"],
        "catalog": _sha256(catalog_path),
    })
    task = {
        "schemaVersion": 1,
        "batchId": batch_id,
        "provider": PROVIDER,
        "contractVersion": CONTRACT_VERSION,
        "sourceFingerprint": source_fp,
        "layoutReviewVersion": layout_review.VERSION,
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "skill": skill,
        "catalog": {
            "path": str(catalog_path),
            "sha256": _sha256(catalog_path),
            "assetIds": [str(item["assetId"]) for item in approved_assets],
            "assets": [{
                key: catalog_by_id[str(item["assetId"])].get(key)
                for key in (
                    "assetId", "tier", "outfit", "shot", "expression", "pose",
                    "moods", "recommendedUses", "preferredTextSide", "accountFit",
                )
            } for item in approved_assets],
        },
        "instructions": {
            "authority": "完整读取 skill.root/SKILL.md 及其要求的参考文件",
            "grounding": "每个画面文案都提供逐字来自标题或批准正文的 sourceQuote",
            "layout": "遵守 layoutSpec 中的标题区、卡片数量和完整几何；角部版式须填 cornerText 和对应引文",
            "photoSelection": (
                "只从 catalog.assets 选择；按账号、内容气质、姿势和留白匹配，"
                "可选素材数量足够时同批不得重复"
            ),
            "output": "只填写 cover-planning-proposals.json，不生成图片",
        },
        "items": task_items,
        "generatedAt": _now(),
    }
    if cover_design.enabled():
        task["instructions"]["designBrief"] = cover_design.BRIEF
    existing_by_index: dict[int, dict] = {}
    existing_path = directory / PLANNING_PROPOSALS_JSON
    if existing_path.is_file():
        existing = read_json(existing_path)
        if existing.get("sourceFingerprint") == source_fp:
            existing_by_index = {
                int(item["index"]): item for item in existing.get("items") or []}
    proposals = {
        "schemaVersion": 1,
        "batchId": batch_id,
        "provider": PROVIDER,
        "contractVersion": CONTRACT_VERSION,
        "sourceFingerprint": source_fp,
        "skillFingerprint": skill["fingerprint"],
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "items": [],
    }
    for item in task_items:
        saved = existing_by_index.get(item["index"], {})
        proposals["items"].append({
            "index": item["index"],
            "recordId": item["recordId"],
            "layout": item["layoutReservation"]["layout"],
            "mainTitle": saved.get("mainTitle", ""),
            "mainTitleSourceQuote": saved.get("mainTitleSourceQuote", ""),
            "subtitle": saved.get("subtitle", ""),
            "subtitleSourceQuote": saved.get("subtitleSourceQuote", ""),
            "cornerText": saved.get("cornerText", ""),
            "cornerTextSourceQuote": saved.get("cornerTextSourceQuote", ""),
            "informationCards": saved.get("informationCards", []),
            "scene": saved.get("scene", ""),
            "visualMetaphor": saved.get("visualMetaphor", ""),
            "photoAssetId": saved.get("photoAssetId", ""),
            "prompt": saved.get("prompt", ""),
            "reason": saved.get("reason", ""),
        })
    write_json(directory / PLANNING_TASK_JSON, task)
    write_json(directory / PLANNING_PROPOSALS_JSON, proposals)
    lines = [
        f"# 自动封面规划任务｜{batch_id}", "",
        f"- Skill：`{skill['root']}`", f"- 契约版本：{CONTRACT_VERSION}",
        f"- 任务指纹：`{source_fp}`", "",
        "完整读取 Skill 与其要求的版式参考后填写提案。不要调用旧 CP/SH/BG 模板。",
        "每段封面文案都必须附一段逐字存在于标题或批准正文的 sourceQuote。", "",
        "逐条按 JSON 的 layoutSpec 填写文案和创意提示词；程序追加固定骨架。"
        "角部版式另填四字角部主题词及引文。", "",
    ]
    if "designBrief" in task["instructions"]:
        lines += ["## 本轮设计要求", "", task["instructions"]["designBrief"], ""]
    for item in task_items:
        lines += [
            f"## D{item['index']}｜{item['title']}", "",
            f"- recordId：`{item['recordId']}`",
            f"- 账号：{item['account']}",
            f"- 固定版式：{item['layoutReservation']['layout']}",
            f"- 核心观点：{item['coreViewpoint'] or '无'}", "",
        ]
    atomic_write(directory / PLANNING_TASK_MD, "\n".join(lines))
    update_manifest(batch_id, artifacts={
        "coverPlanningTask": PLANNING_TASK_JSON,
        "coverPlanningTaskReview": PLANNING_TASK_MD,
        "coverPlanningProposals": PLANNING_PROPOSALS_JSON,
    })
    return task


def _validate_quote(quote: str, haystack: str, label: str) -> str:
    value = str(quote or "").strip()
    if not value or value not in haystack:
        raise XingzuoCoverError(f"{label} 的 sourceQuote 必须逐字来自标题或批准正文")
    return value


def _validate_proposals(task: dict, payload: dict) -> list[dict]:
    for key in ("batchId", "provider", "contractVersion", "sourceFingerprint"):
        if payload.get(key) != task.get(key):
            raise XingzuoCoverError(f"封面规划提案 {key} 不匹配")
    if payload.get("skillFingerprint") != task["skill"]["fingerprint"]:
        raise XingzuoCoverError("封面规划使用的 Skill 版本与任务不一致")
    expected = {int(item["index"]): item for item in task["items"]}
    catalog_path = Path(str(task.get("catalog", {}).get("path") or ""))
    if not catalog_path.is_file():
        raise XingzuoCoverError(f"封面任务中的素材编目不存在：{catalog_path}")
    if _sha256(catalog_path) != task.get("catalog", {}).get("sha256"):
        raise XingzuoCoverError("封面任务中的素材编目哈希已变化")
    _, _, assets = _catalog(catalog_path)
    seen, result = set(), []
    for raw in payload.get("items") or []:
        try:
            index = int(raw["index"])
        except (KeyError, TypeError, ValueError):
            raise XingzuoCoverError("封面规划包含无效 index") from None
        if index in seen or index not in expected:
            raise XingzuoCoverError(f"封面规划 D{index} 无效或重复")
        base = expected[index]
        if str(raw.get("recordId") or "") != base["recordId"]:
            raise XingzuoCoverError(f"D{index} recordId 不匹配")
        layout = str(raw.get("layout") or "").strip()
        if layout != base["layoutReservation"]["layout"]:
            raise XingzuoCoverError(f"D{index} 必须使用已保留版式 {base['layoutReservation']['layout']}")
        main = str(raw.get("mainTitle") or "").strip()
        if not main:
            raise XingzuoCoverError(f"D{index} 缺少主标题")
        subtitle = str(raw.get("subtitle") or "").strip()
        if not subtitle:
            raise XingzuoCoverError(f"D{index} 缺少副标题")
        haystack = f"{base['title']}\n{base['coreViewpoint']}\n{base['approvedContent']}"
        main_quote = _validate_quote(
            raw.get("mainTitleSourceQuote"), haystack, f"D{index} 主标题")
        subtitle_quote = _validate_quote(
            raw.get("subtitleSourceQuote"), haystack, f"D{index} 副标题")
        corner = str(raw.get("cornerText") or "").strip()
        cards = raw.get("informationCards")
        if not isinstance(cards, list) or len(cards) > 6:
            raise XingzuoCoverError(f"D{index} informationCards 必须是最多6项的数组")
        normalized_cards = []
        for number, card in enumerate(cards, 1):
            if not isinstance(card, dict):
                raise XingzuoCoverError(f"D{index} 信息卡{number}必须是对象")
            text = str(card.get("text") or "").strip()
            if not text:
                raise XingzuoCoverError(f"D{index} 信息卡{number}缺少文字")
            normalized_cards.append({
                "text": text,
                "sourceQuote": _validate_quote(
                    card.get("sourceQuote"), haystack, f"D{index} 信息卡{number}"),
            })
        asset_id = str(raw.get("photoAssetId") or "").strip()
        asset = assets.get(asset_id)
        if not asset or not _approved_reference_asset(asset):
            raise XingzuoCoverError(
                f"D{index} photoAssetId 不在已批准参考图目录：{asset_id}")
        catalog_root = Path(task["catalog"]["path"]).parent
        master = (catalog_root / str(asset.get("masterPath") or "")).resolve()
        if not master.is_file() or _sha256(master) != asset.get("sourceSha256"):
            raise XingzuoCoverError(f"D{index} 照片源文件缺失或哈希不一致：{asset_id}")
        scene = str(raw.get("scene") or "").strip()
        metaphor = str(raw.get("visualMetaphor") or "").strip()
        prompt = str(raw.get("prompt") or "").strip()
        reason = str(raw.get("reason") or "").strip()
        if not scene or not metaphor or len(prompt) < 100 or len(reason) < 4:
            raise XingzuoCoverError(f"D{index} 场景、隐喻、提示词或理由不完整")
        if main not in prompt or subtitle not in prompt:
            raise XingzuoCoverError(f"D{index} 提示词必须包含主标题和副标题原文")
        item = {
            "index": index,
            "recordId": base["recordId"],
            "account": base["account"],
            "videoTitle": MANAGEMENT_PREFIX.sub("", base["title"]),
            "layout": layout,
            "layoutReservation": copy.deepcopy(base["layoutReservation"]),
            "mainTitle": main,
            "mainTitleSourceQuote": main_quote,
            "subtitle": subtitle,
            "subtitleSourceQuote": subtitle_quote,
            "informationCards": normalized_cards,
            "scene": scene,
            "visualMetaphor": metaphor,
            "photoAssetId": asset_id,
            "sourcePhoto": str(master),
            "sourcePhotoSha256": asset["sourceSha256"],
            "auxiliaryAssets": copy.deepcopy(base.get("auxiliaryAssets") or []),
            "prompt": prompt,
            "reason": reason,
        }
        if task.get("layoutReviewVersion") == layout_review.VERSION:
            item["layoutSpec"] = base["layoutSpec"]
            if base.get("designReviewVersion") == cover_design.VERSION:
                item["designReviewVersion"] = cover_design.VERSION
            if base.get("fixedMainTitle"):
                item["fixedMainTitle"] = base["fixedMainTitle"]
            if corner:
                item["cornerText"] = corner
                item["cornerTextSourceQuote"] = _validate_quote(
                    raw.get("cornerTextSourceQuote"), haystack, f"D{index} 角部主题词")
            item["prompt"] = layout_review.compose_prompt(item, prompt)
        result.append(item)
        seen.add(index)
    missing = sorted(set(expected) - seen)
    selected_assets = [item["photoAssetId"] for item in result]
    eligible_count = len(task.get("catalog", {}).get("assetIds") or [])
    if (len(expected) > 1 and eligible_count >= len(expected)
            and len(set(selected_assets)) != len(selected_assets)):
        raise XingzuoCoverError(
            "已批准参考图数量足够时，同一批次不得重复使用 photoAssetId")
    if missing:
        raise XingzuoCoverError("封面规划缺少：" + "、".join(f"D{x}" for x in missing))
    return sorted(result, key=lambda item: item["index"])


def apply_proposals(batch_id: str, *, dry_run: bool = False) -> dict:
    manifest = read_manifest(batch_id)
    if manifest.get("stage") != "rendered" or not _cover_policy(manifest):
        raise XingzuoCoverError("封面方案只能应用到已启用新流程的 rendered 批次")
    directory = job_dir(batch_id)
    task_path = directory / PLANNING_TASK_JSON
    proposal_path = directory / PLANNING_PROPOSALS_JSON
    if not task_path.is_file() or not proposal_path.is_file():
        raise XingzuoCoverError("缺少封面规划任务或提案")
    task = read_json(task_path)
    raw_payload = read_json(proposal_path)
    publish_lexicon = load_publish_lexicon()
    if (task.get("publishLexiconFingerprint") != publish_lexicon.fingerprint
            or raw_payload.get("publishLexiconFingerprint") != publish_lexicon.fingerprint):
        raise XingzuoCoverError("纠错词表在封面 prepare 后发生变化，请重新 prepare")
    payload = copy.deepcopy(raw_payload)
    publish_changes = []
    normalized_items = []
    for raw_item in payload.get("items") or []:
        item, changes = normalize_cover_item(raw_item, publish_lexicon)
        normalized_items.append(item)
        publish_changes.extend(changes)
    payload["items"] = normalized_items
    items = _validate_proposals(task, payload)
    plan = {
        "schemaVersion": 1,
        "batchId": batch_id,
        "provider": PROVIDER,
        "contractVersion": CONTRACT_VERSION,
        "sourceFingerprint": task["sourceFingerprint"],
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "publishTextChanges": publish_changes,
        "skill": task["skill"],
        "items": items,
        "generatedAt": _now(),
    }
    plan_fp = _fingerprint(plan)
    summary = {"batchId": batch_id, "items": len(items),
               "creativePlanFingerprint": plan_fp, "dryRun": dry_run,
               "publishLexiconFingerprint": publish_lexicon.fingerprint,
               "publishTextChanges": publish_changes}
    production_path = directory / PRODUCTION_TASK_JSON
    state_path = directory / PRODUCTION_STATE_JSON
    if production_path.exists():
        creative_path = directory / CREATIVE_PLAN_JSON
        if not creative_path.is_file() or not state_path.is_file():
            raise XingzuoCoverError(
                "封面生产任务已存在但方案或状态缺失，拒绝覆盖不可变任务")
        existing_plan = read_json(creative_path)
        existing_contract = copy.deepcopy(existing_plan)
        candidate_contract = copy.deepcopy(plan)
        existing_contract.pop("generatedAt", None)
        candidate_contract.pop("generatedAt", None)
        if existing_contract != candidate_contract:
            raise XingzuoCoverError(
                "封面生产任务已经冻结；方案变化时不得覆盖或重复付费生成")
        existing_production = read_json(production_path)
        existing_state = read_json(state_path)
        existing_fp = _fingerprint(existing_production)
        if existing_state.get("productionFingerprint") != existing_fp:
            raise XingzuoCoverError("既有封面生产状态不属于不可变任务")
        return {
            "batchId": batch_id,
            "items": len(items),
            "creativePlanFingerprint": existing_production.get(
                "creativePlanFingerprint", _fingerprint(existing_plan)),
            "dryRun": dry_run,
            "reused": True,
            "imageBackend": existing_production.get("imageBackend", "fluxport"),
        }
    runtime = _image_runtime(task["skill"])
    summary.update(runtime)
    if dry_run:
        return summary
    strict = task.get("layoutReviewVersion") == layout_review.VERSION
    if strict:
        _review_plans(directory, items)
    production_items = []
    state_items = []
    for ordinal, item in enumerate(items, 1):
        paths = _production_paths(item, ordinal)
        production_item = {**copy.deepcopy(item), **paths}
        if item.get("designReviewVersion") == cover_design.VERSION:
            production_item["recentCovers"] = cover_design.history(
                directory, item["account"], item["recordId"])
        production_items.append(production_item)
        state_items.append({
            "index": item["index"], "recordId": item["recordId"],
            "status": "pending", "attempts": [], "finalDecision": "", **paths,
        })
    production = {
        "schemaVersion": 1,
        "batchId": batch_id,
        "provider": PROVIDER,
        "contractVersion": CONTRACT_VERSION,
        "creativePlanFingerprint": plan_fp,
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "skill": task["skill"],
        **runtime,
        "requestPolicy": {
            "maximumSubmissionsPerItem": MAX_ATTEMPTS,
            **({"timeoutAction": "recover existing Codex output; never resubmit"}
               if runtime["imageBackend"] == "codex" else
               {"persistTaskIdBeforePolling": True,
                "timeoutAction": "recover existing task-id; never resubmit"}),
            "thirdVisualFailure": "accepted_after_max_attempts",
            "thirdLayoutFailure": LAYOUT_REVIEW_REQUIRED,
            "technicalFailure": "stop without upload",
        },
        "items": production_items,
        "generatedAt": _now(),
    }
    if strict:
        production["layoutReviewVersion"] = layout_review.VERSION
    production_fp = _fingerprint(production)
    state = {
        "schemaVersion": 1,
        "batchId": batch_id,
        "provider": PROVIDER,
        "contractVersion": CONTRACT_VERSION,
        "productionFingerprint": production_fp,
        "items": state_items,
        "updatedAt": _now(),
    }
    write_json(directory / CREATIVE_PLAN_JSON, plan)
    write_json(directory / PRODUCTION_TASK_JSON, production)
    write_json(directory / PRODUCTION_STATE_JSON, state)
    record_job_policy_report(
        batch_id, publish_lexicon, stage="cover_apply", changes=publish_changes)
    lines = [
        f"# 自动封面生产任务｜{batch_id}", "",
        f"- Skill：`{task['skill']['root']}`",
        f"- 生图方式为 `{production['imageBackend']}`。只用本任务运行器 `{production['runtimeScript']}`，禁止切换接口。",
        f"- 生产任务：`{directory / PRODUCTION_TASK_JSON}`",
        f"- 运行状态：`{directory / PRODUCTION_STATE_JSON}`", "",
        "完整读取 Skill。逐条使用 runtimeScript 生成或恢复结果，并查看每张成图。",
        "先取得本批全部成图，再运行 record-qa；运行器会调用独立 Agent 对照版式和同批构图。",
        "第1/2次视觉失败时记录原因、改提示词再重试。第3次独立版式审核仍失败时转人工处理；"
        "版式已通过的其他视觉告警按既有策略处理。技术失败不得强制通过。", "",
    ]
    for item in production_items:
        lines += [
            f"## D{item['index']}｜{item['videoTitle']}", "",
            f"- recordId：`{item['recordId']}`",
            f"- 版式：{item['layout']}",
            f"- 人物素材：{item['photoAssetId']}",
            f"- 最终 JPG：`{item['uploadPath']}`", "",
        ]
    atomic_write(directory / PRODUCTION_TASK_MD, "\n".join(lines))
    update_manifest(batch_id, artifacts={
        "coverCreativePlan": CREATIVE_PLAN_JSON,
        "coverCreativePlanFingerprint": plan_fp,
        "coverProductionTask": PRODUCTION_TASK_JSON,
        "coverProductionState": PRODUCTION_STATE_JSON,
        "coverProductionTaskReview": PRODUCTION_TASK_MD,
    })
    return summary


def _verify_image(path: Path, label: str) -> tuple[int, int, str]:
    if not path.is_file() or path.stat().st_size == 0:
        raise XingzuoCoverError(f"缺少{label}：{path}")
    try:
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            width, height = image.size
    except Exception as error:
        raise XingzuoCoverError(f"{label}无法解码：{path}：{error}") from None
    if height <= 0 or abs(width / height - 0.75) > 0.002:
        raise XingzuoCoverError(f"{label}不是3:4：{width}x{height}")
    return width, height, _sha256(path)


def blocked_layout_items(state: dict) -> list[dict]:
    """Include third-attempt layout failures accepted before the gate was added."""
    blocked = []
    for item in state.get("items", []):
        attempts = item.get("attempts") or []
        last = attempts[-1] if attempts else {}
        review = (last.get("visualQa") or {}).get("layoutReview") or {}
        if item.get("status") == LAYOUT_REVIEW_REQUIRED or (
                len(attempts) == MAX_ATTEMPTS and item.get("finalDecision") == "accepted_after_max_attempts"
                and review.get("passed") is False):
            blocked.append({"index": int(item["index"]), "recordId": item.get("recordId"),
                            "imagePath": last.get("outputPath"), "reason": review.get("reason")})
    return blocked


def finalize(batch_id: str) -> dict:
    manifest = read_manifest(batch_id)
    if manifest.get("stage") not in {"rendered", "cover_generated"}:
        raise XingzuoCoverError(
            f"封面终稿要求 rendered/cover_generated，当前为 {manifest.get('stage')}")
    if not _cover_policy(manifest):
        raise XingzuoCoverError("该批次未启用 xingzuo-cover v1")
    directory = job_dir(batch_id)
    task = read_json(directory / PRODUCTION_TASK_JSON)
    state = read_json(directory / PRODUCTION_STATE_JSON)
    if state.get("productionFingerprint") != _fingerprint(task):
        raise XingzuoCoverError("封面生产状态不属于当前不可变任务")
    blocked = blocked_layout_items(state)
    if blocked:
        indexes = "、".join(f"D{item['index']}" for item in blocked)
        raise XingzuoCoverError(f"{indexes} 第3次版式审核未通过，需人工处理，禁止生成发布报告")
    publish_lexicon = load_publish_lexicon()
    if task.get("publishLexiconFingerprint") != publish_lexicon.fingerprint:
        raise XingzuoCoverError(
            "纠错词表在封面生产任务冻结后发生变化，拒绝发布；请重新规划封面")
    expected = {int(item["index"]): item for item in task.get("items") or []}
    states = {int(item["index"]): item for item in state.get("items") or []}
    if set(states) != set(expected):
        raise XingzuoCoverError("封面生产状态未完整覆盖任务")
    _, approved = _approved_items(batch_id, manifest)
    selected_records = {
        int(item["index"]): str(item.get("recordId") or "") for item in approved
    }
    task_records = {index: item["recordId"] for index, item in expected.items()}
    if selected_records != task_records:
        raise XingzuoCoverError("当前选中记录或 recordId 已变化，拒绝封面终稿")
    completed = []
    for index in sorted(expected):
        item, progress = expected[index], states[index]
        if str(progress.get("recordId") or "") != item["recordId"]:
            raise XingzuoCoverError(f"D{index} 生产状态 recordId 不匹配")
        decision = str(progress.get("finalDecision") or "")
        if decision not in {"passed", "accepted_after_max_attempts"}:
            raise XingzuoCoverError(f"D{index} 尚未形成可发布的自动质检结论")
        attempts = progress.get("attempts") or []
        if not 1 <= len(attempts) <= MAX_ATTEMPTS:
            raise XingzuoCoverError(f"D{index} 尝试次数必须为1~{MAX_ATTEMPTS}")
        if decision == "accepted_after_max_attempts" and len(attempts) != MAX_ATTEMPTS:
            raise XingzuoCoverError(f"D{index} 只有第3次才能带视觉告警强制接受")
        for number, attempt in enumerate(attempts, 1):
            if int(attempt.get("attempt", 0)) != number:
                raise XingzuoCoverError(f"D{index} 第{number}次尝试序号不连续")
            if not attempt.get("promptSha256") or not attempt.get("outputSha256"):
                raise XingzuoCoverError(f"D{index} 第{number}次尝试缺少提示词或输出哈希")
            if task.get("imageBackend") == "codex" and attempt.get("imageBackend") != "codex":
                raise XingzuoCoverError(f"D{index} 第{number}次尝试缺少 Codex 生图记录")
            visual = attempt.get("visualQa") or {}
            if task.get("layoutReviewVersion") == layout_review.VERSION:
                planning_review = attempt.get("planningReview") or {}
                visual_review = visual.get("layoutReview") or {}
                layout_review.verify_receipt(directory, planning_review, "plan", index, attempt["promptSha256"])
                layout_review.verify_receipt(directory, visual_review, "visual", index, attempt["outputSha256"])
                if item.get("designReviewVersion") == cover_design.VERSION:
                    cover_design.validate_evidence(visual_review)
                if (not planning_review.get("passed")
                        or planning_review.get("sessionId") == visual_review.get("sessionId")
                        or (visual.get("decision") == "passed" and not visual_review.get("passed"))):
                    raise XingzuoCoverError(f"D{index} 第{number}次尝试缺少有效独立审核")
            if number < len(attempts):
                if (attempt.get("status") != "visual_rejected"
                        or visual.get("decision") != "retry"
                        or not str(visual.get("reason") or "").strip()):
                    raise XingzuoCoverError(
                        f"D{index} 第{number}次并非有理由的视觉失败，不能计入重试")
            elif (attempt.get("status") != "accepted"
                  or visual.get("decision") != decision):
                raise XingzuoCoverError(f"D{index} 最终尝试缺少自动视觉接受记录")
        master = _resolve_job_path(directory, progress.get("masterPath"))
        upload = _resolve_job_path(directory, progress.get("uploadPath"))
        provenance_path = _resolve_job_path(directory, progress.get("provenancePath"))
        qa_path = _resolve_job_path(directory, progress.get("visualQaPath"))
        master_size = _verify_image(master, f"D{index} PNG母版")
        upload_size = _verify_image(upload, f"D{index} JPG发布件")
        final_attempt = attempts[-1]
        if final_attempt.get("outputSha256") != master_size[2]:
            raise XingzuoCoverError(f"D{index} 最终尝试哈希与PNG母版不一致")
        if not provenance_path.is_file():
            raise XingzuoCoverError(f"D{index} 缺少 provenance JSON")
        provenance = read_json(provenance_path)
        if provenance.get("record_id") != item["recordId"]:
            raise XingzuoCoverError(f"D{index} provenance record_id 不匹配")
        if provenance.get("output_sha256") != upload_size[2]:
            raise XingzuoCoverError(f"D{index} provenance JPG 哈希失效")
        capture = provenance.get("source_capture") or {}
        if capture.get("source_file_sha256") != item["sourcePhotoSha256"]:
            raise XingzuoCoverError(f"D{index} provenance 来源照片哈希不匹配")
        if capture.get("source_asset_id") != item["photoAssetId"]:
            raise XingzuoCoverError(f"D{index} provenance assetId 不匹配")
        if not qa_path.is_file():
            raise XingzuoCoverError(f"D{index} 缺少 visual-qa.json")
        qa = read_json(qa_path)
        if (qa.get("recordId") != item["recordId"]
                or qa.get("decision") != decision
                or qa.get("masterSha256") != master_size[2]
                or qa.get("reviewerRole") != "pipeline-ai"):
            raise XingzuoCoverError(f"D{index} 自动视觉质检审计不匹配")
        if (task.get("layoutReviewVersion") == layout_review.VERSION
                and qa.get("layoutReview") != (final_attempt.get("visualQa") or {}).get("layoutReview")):
            raise XingzuoCoverError(f"D{index} 终稿独立审核收据不匹配")
        completed.append({
            "index": index,
            "recordId": item["recordId"],
            "provider": PROVIDER,
            "imageBackend": task.get("imageBackend", "fluxport"),
            "layout": item["layout"],
            "photoAssetId": item["photoAssetId"],
            "masterPath": _relative_job_path(directory, master),
            "uploadPath": _relative_job_path(directory, upload),
            "provenancePath": _relative_job_path(directory, provenance_path),
            "visualQaPath": _relative_job_path(directory, qa_path),
            "masterSha256": master_size[2],
            "uploadSha256": upload_size[2],
            "attempts": len(attempts),
            "visualQaDecision": decision,
            "visualWarnings": list(qa.get("warnings") or []),
        })
    report = {
        "schemaVersion": 1,
        "batchId": batch_id,
        "provider": PROVIDER,
        "contractVersion": CONTRACT_VERSION,
        "productionFingerprint": state["productionFingerprint"],
        "completedAt": _now(),
        "items": completed,
    }
    write_json(directory / PRODUCTION_COMPLETE_JSON, report)
    artifacts = {
        "coverProductionComplete": PRODUCTION_COMPLETE_JSON,
        "covers": len(completed),
        "coverVisualWarnings": sum(
            item["visualQaDecision"] == "accepted_after_max_attempts"
            for item in completed),
    }
    if manifest.get("stage") == "rendered":
        advance_stage(batch_id, "cover_generated", artifacts=artifacts)
    else:
        update_manifest(batch_id, artifacts=artifacts)
    return report


def main() -> int:
    config.ensure_utf8_stdout()
    parser = argparse.ArgumentParser(
        description="xingzuo-cover 的 liveclip 任务契约与技术终稿校验")
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--job", required=True)
    apply = sub.add_parser("apply")
    apply.add_argument("--job", required=True)
    apply.add_argument("--dry-run", action="store_true")
    final = sub.add_parser("finalize")
    final.add_argument("--job", required=True)
    manual = sub.add_parser("manual-prepare")
    manual.add_argument("--draft", required=True, type=Path)
    manual.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            result = prepare_task(args.job)
        elif args.command == "apply":
            result = apply_proposals(args.job, dry_run=args.dry_run)
        elif args.command == "manual-prepare":
            result = prepare_manual(args.draft, apply=args.apply)
        else:
            result = finalize(args.job)
    except Exception as error:
        print(f"[xingzuo-cover] ERROR: {error}", file=os.sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
