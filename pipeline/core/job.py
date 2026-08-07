# -*- coding: utf-8 -*-
"""批次与阶段状态机。

每批素材一个 jobs/<batch-id>/ 目录，manifest.json 是唯一状态源：
  {batchId, sourcePath, stage, status, artifacts, error, createdAt}
stage 只允许按序前进：
  created → transcribed → corrected → planned → awaiting_selection → selected → rendered
任意阶段可挂 failed（error 记录原因）。agent 间不共享内存，只共享文件 + manifest。
"""
import json
import time
from pathlib import Path

from .utils import read_json, write_json
from ..config import JOBS_DIR, SOURCE_MANIFEST

STAGES = [
    "created", "transcribed", "corrected", "sanitized", "planned",
    "awaiting_selection", "selected", "rendered",
]

STATUS_NAMES = {
    0: "成功", 1: "失败", 2: "可重试超时", 3: "数据不完整",
}


class JobStateError(RuntimeError):
    """阶段不匹配（agent 必须停下汇报，不得擅自跳过）。"""


def new_batch_id() -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    suffix = f"{int(time.time() * 1000) % 0x10000:04x}"
    return f"b{stamp}_{suffix}"


def job_dir(batch_id: str) -> Path:
    return JOBS_DIR / batch_id


def _register_source(batch_id: str, source_path: str) -> None:
    """源视频绝对路径登记（重素材不复制，原地引用）。"""
    entries = []
    if SOURCE_MANIFEST.exists():
        entries = read_json(SOURCE_MANIFEST)
    if not any(e.get("batchId") == batch_id for e in entries):
        entries.append({
            "batchId": batch_id,
            "sourcePath": source_path,
            "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
    write_json(SOURCE_MANIFEST, entries)


def create_job(source_path: str) -> dict:
    batch_id = new_batch_id()
    d = job_dir(batch_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "logs").mkdir(parents=True, exist_ok=True)
    manifest = {
        "batchId": batch_id,
        "sourcePath": source_path,
        "stage": "created",
        "status": "ok",
        "artifacts": {},
        "error": None,
        "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    write_json(d / "manifest.json", manifest)
    _register_source(batch_id, source_path)
    return manifest


def read_manifest(batch_id: str) -> dict:
    p = job_dir(batch_id) / "manifest.json"
    if not p.exists():
        raise JobStateError(f"找不到批次 {batch_id}（jobs/ 下无 manifest.json）")
    return read_json(p)


def update_manifest(batch_id: str, *, stage=None, status=None, error=None,
                    artifacts=None) -> dict:
    manifest = read_manifest(batch_id)
    if stage is not None:
        manifest["stage"] = stage
    if status is not None:
        manifest["status"] = status
    if error is not None:
        manifest["error"] = error
    if artifacts is not None:
        manifest["artifacts"] = {**manifest.get("artifacts", {}), **artifacts}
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
    from ..config import DEEPSEEK_API_KEY, FEISHU_APP_ID
    if which == "deepseek" and not DEEPSEEK_API_KEY:
        raise SystemExit("缺少 DEEPSEEK_API_KEY：请填进项目根 .env（不要贴在对话里）。")
    if which == "feishu" and not FEISHU_APP_ID:
        raise SystemExit(
            "缺少飞书凭据（FEISHU_APP_ID/SECRET/BASE_TOKEN/TABLE_ID）："
            "请按 docs/feishu-setup.md 创建应用并配置 .env。"
        )
