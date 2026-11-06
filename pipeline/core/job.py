# -*- coding: utf-8 -*-
"""批次与阶段状态机。

每批素材一个 jobs/<batch-id>/ 目录，manifest.json 是唯一状态源：
  {batchId, sourcePath, stage, status, artifacts, error, createdAt}
单轮 stage 只允许按序前进；workflow reselect 正式切换选题轮次时，
归档旧轮、轮换 run-id 并沿用两遍纠错，从 corrected 开始新轮：
  created → transcribed → corrected → topic_candidates → planned
  → awaiting_selection → selected（历史兼容）→ subtitle_approved
  → layout_ready → rendered → cover_generated → completed
任意阶段可挂 failed（error 记录原因）。agent 间不共享内存，只共享文件 + manifest。
"""
import copy
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .utils import read_json, write_json
from ..config import JOBS_DIR, SOURCE_MANIFEST

STAGES = [
    "created", "transcribed", "corrected", "sanitized", "topic_candidates", "planned",
    "awaiting_selection", "selected", "subtitle_approved", "layout_ready", "rendered",
    "cover_generated",
    "completed",
]

STATUS_NAMES = {
    0: "成功", 1: "失败", 2: "可重试超时", 3: "数据不完整",
}


class JobStateError(RuntimeError):
    """阶段不匹配（agent 必须停下汇报，不得擅自跳过）。"""


_UNSET = object()
INGEST_LOCK_TIMEOUT_SECONDS = 30
INGEST_LOCK_STALE_SECONDS = 10 * 60


def new_batch_id() -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    suffix = uuid.uuid4().hex[:12]
    return f"b{stamp}_{suffix}"


def job_dir(batch_id: str) -> Path:
    return JOBS_DIR / batch_id


@contextmanager
def ingest_lock():
    """Serialize job creation and updates to the shared source registry."""
    SOURCE_MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    path = SOURCE_MANIFEST.with_name(SOURCE_MANIFEST.name + ".lock")
    token = uuid.uuid4().hex
    deadline = time.monotonic() + INGEST_LOCK_TIMEOUT_SECONDS
    while True:
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(f"{token}\n{os.getpid()}\n{time.time()}\n")
            break
        except FileExistsError:
            try:
                stale = time.time() - path.stat().st_mtime > INGEST_LOCK_STALE_SECONDS
            except FileNotFoundError:
                continue
            if stale:
                path.unlink(missing_ok=True)
                continue
            if time.monotonic() >= deadline:
                raise JobStateError("素材登记正被另一个进程占用，请稍后重试")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            owner = path.read_text(encoding="utf-8").splitlines()[0]
        except (FileNotFoundError, IndexError):
            owner = ""
        if owner == token:
            path.unlink(missing_ok=True)


def _register_source(batch_id: str, source_path: str,
                     ip_profile: dict | None = None) -> None:
    """源视频绝对路径登记（重素材不复制，原地引用）。"""
    entries = []
    if SOURCE_MANIFEST.exists():
        entries = read_json(SOURCE_MANIFEST)
    if not any(e.get("batchId") == batch_id for e in entries):
        entry = {
            "batchId": batch_id,
            "sourcePath": source_path,
            "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if ip_profile:
            entry["ipId"] = ip_profile.get("id")
            entry["ipName"] = ip_profile.get("name")
        entries.append(entry)
    write_json(SOURCE_MANIFEST, entries)


def create_job(source_path: str, ip_profile: dict | None = None) -> dict:
    with ingest_lock():
        batch_id = new_batch_id()
        d = job_dir(batch_id)
        try:
            d.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise JobStateError(f"批次号意外重复：{batch_id}") from None
        (d / "logs").mkdir(parents=True, exist_ok=False)
        manifest = {
            "batchId": batch_id,
            "sourcePath": source_path,
            "stage": "created",
            "status": "ok",
            "artifacts": {},
            "error": None,
            "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if ip_profile:
            manifest["ipProfile"] = copy.deepcopy(ip_profile)
        write_json(d / "manifest.json", manifest)
        _register_source(batch_id, source_path, ip_profile)
    return manifest


def read_manifest(batch_id: str) -> dict:
    p = job_dir(batch_id) / "manifest.json"
    if not p.exists():
        raise JobStateError(f"找不到批次 {batch_id}（jobs/ 下无 manifest.json）")
    manifest = read_json(p)
    # Older jobs predate the Hermes controller.  Defaults are supplied in
    # memory so merely inspecting a legacy batch never rewrites user data.
    manifest.setdefault("orchestration", {})
    return manifest


def record_batch_key(batch_id: str) -> str:
    """Use the stored Feishu row namespace when an existing job declares one."""
    if not (job_dir(batch_id) / "manifest.json").exists():
        return batch_id
    round_info = read_manifest(batch_id)["orchestration"].get("topicRound") or {}
    return str(round_info.get("key") or batch_id)


def update_manifest(batch_id: str, *, stage=None, status=None, error=_UNSET,
                    artifacts=None, orchestration=None,
                    cover_pipeline=_UNSET, isolated_topics=_UNSET,
                    subtitle_recheck=_UNSET) -> dict:
    manifest = read_manifest(batch_id)
    if stage is not None:
        manifest["stage"] = stage
    if status is not None:
        manifest["status"] = status
    if error is not _UNSET:
        manifest["error"] = error
    if artifacts is not None:
        manifest["artifacts"] = {**manifest.get("artifacts", {}), **artifacts}
    if orchestration is not None:
        manifest["orchestration"] = copy.deepcopy(orchestration)
    if cover_pipeline is not _UNSET:
        manifest["coverPipeline"] = copy.deepcopy(cover_pipeline)
    if isolated_topics is not _UNSET:
        manifest["isolatedTopics"] = copy.deepcopy(isolated_topics)
    if subtitle_recheck is not _UNSET:
        manifest["subtitleRecheck"] = copy.deepcopy(subtitle_recheck)
    write_json(job_dir(batch_id) / "manifest.json", manifest)
    return manifest


def require_stage(batch_id: str, expected: str) -> dict:
    """前置校验：阶段不匹配即抛 JobStateError。expected 是「必须已到达」的阶段。"""
    manifest = read_manifest(batch_id)
    got = manifest.get("stage", "created")
    if STAGES.index(got) < STAGES.index(expected):
        raise JobStateError(
            f"批次 {batch_id} 当前阶段 {got}，需要先完成 {expected}（阶段序："
            + " → ".join(STAGES) + "）"
        )
    return manifest


def advance_stage(batch_id: str, new_stage: str, artifacts=None) -> dict:
    manifest = read_manifest(batch_id)
    got = manifest.get("stage", "created")
    if STAGES.index(new_stage) <= STAGES.index(got):
        raise JobStateError(f"批次 {batch_id} 阶段已到 {got}，不能回退到 {new_stage}")
    return update_manifest(batch_id, stage=new_stage, status="ok",
                           error=None, artifacts=artifacts)


def require_creds(which: str) -> None:
    from ..config import FEISHU_APP_ID
    if which == "feishu" and not FEISHU_APP_ID:
        raise SystemExit(
            "缺少飞书凭据（FEISHU_APP_ID/SECRET/BASE_TOKEN/TABLE_ID）："
            "请按 docs/feishu-setup.md 创建应用并配置 .env。"
        )
    if which != "feishu":
        raise ValueError(f"未知凭据类型：{which}")
