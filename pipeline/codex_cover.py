"""Codex image-to-image for frozen LiveClip tasks. Delegate QA/export to xingzuo-cover."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import uuid

from PIL import Image

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline import codex_image, config, cover_layout_review as review
from pipeline.core.execution_lock import execution_lock
from pipeline.core.utils import read_json, write_json
from pipeline.xingzuo_cover import (
    MAX_ATTEMPTS, _now, _resolve_job_path, _sha256, resolve_skill_dir,
)


def _runtime():
    scripts = resolve_skill_dir() / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        import liveclip_cover_runtime
        return liveclip_cover_runtime
    finally:
        sys.path.pop(0)


def _prepare(rt, root, item, progress):
    attempts = progress["attempts"]
    number = len(attempts) + 1
    if number > MAX_ATTEMPTS or (attempts and (
            attempts[-1]["status"] != "visual_rejected" or not progress.get("nextPrompt"))):
        raise ValueError("仅允许首次生成或有审核记录的返修，最多三次")
    prompt = review.compose_prompt(item, rt._prompt_for(item, progress))
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    if attempts and attempts[-1]["promptSha256"] == digest:
        raise ValueError("返修提示词未变化")
    plan = review.review_prompt(root, item, prompt)
    if not plan["passed"]:
        raise ValueError(f"生图前独立版式审核退回：{plan['reason']}")

    folder = _resolve_job_path(root, item["outputDir"])
    output = folder / f"attempt-{number}.png"
    events = folder / f"codex-{number}.jsonl"
    if output.exists() or events.exists():
        raise FileExistsError("已存在本次生成记录或成图，拒绝覆盖")
    photo = Path(item["sourcePhoto"])
    crop = progress.get("referenceCrop") or {}
    if crop and _sha256(photo) != crop["sourceSha256"]:
        raise ValueError("裁切参考图来源变化")
    first = rt._prep_image(photo, folder / f"input-{number}.jpg", crop.get("box"))
    if crop and _sha256(first) != crop["previewSha256"]:
        raise ValueError("裁切参考图与审核预览不一致")
    inputs = [first]
    for pos, asset in enumerate(item.get("auxiliaryAssets") or [], 1):
        raw = (asset.get("path") or asset.get("sourcePath")) if isinstance(asset, dict) else asset
        inputs.append(rt._prep_image(Path(raw).expanduser(), folder / f"input-{number}-aux-{pos}.jpg"))
    attempt = {
        "attempt": number, "imageBackend": "codex", "status": "awaiting_codex",
        "requestId": uuid.uuid4().hex, "prompt": prompt, "promptSha256": digest,
        "planningReview": plan, "preparedAt": _now(),
        "preparedInputs": [{"path": p.relative_to(root).as_posix(), "sha256": _sha256(p)}
                           for p in inputs],
        "outputPath": output.relative_to(root).as_posix(),
        "eventsPath": events.relative_to(root).as_posix(),
    }
    if crop:
        attempt["referenceCrop"] = crop
    attempts.append(attempt)
    progress.update(status="awaiting_codex", latestPlanningReview=plan)
    progress.pop("nextPrompt", None)
    progress.pop("qaStatus", None)
    return attempt


def _accept(rt, source, output, attempt, progress):
    # A crash after the file write can be resumed only with the identical image.
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest in {p["sha256"] for p in attempt["preparedInputs"]}:
        raise ValueError("不能把参考图作为成图")
    temp = output.with_suffix(".png.part")
    try:
        temp.write_bytes(data)
        with Image.open(temp) as image:
            if image.format != "PNG" or image.is_animated:
                raise ValueError("Codex 成图必须是单张 PNG")
            image.load()
        size = rt._verify_image(temp)
        if output.exists():
            if _sha256(output) != digest:
                raise FileExistsError("目标尝试文件已存在且内容不符")
        else:
            temp.replace(output)
    finally:
        temp.unlink(missing_ok=True)
    attempt.update(status="awaiting_visual_qa", outputSha256=digest,
                   size=list(size), completedAt=_now())
    attempt.pop("lastError", None)
    progress["status"] = "awaiting_visual_qa"


def run_one(rt, task_path, state_path, index, command="run", *, image=None, request_id=None):
    root = task_path.resolve().parent
    with execution_lock(state_path.with_suffix(state_path.suffix + ".guard")):
        task, state = read_json(task_path), read_json(state_path)
        rt._validate_contract(task, state)
        if task.get("imageBackend") != "codex" or task.get("layoutReviewVersion") != review.VERSION:
            raise ValueError("需要已冻结的 Codex 生图任务和独立版式审核")
        item = rt._task_item(task, index)
        progress = rt._state_item(state, index)
        if progress.get("finalDecision") or progress["status"] == "awaiting_visual_qa":
            if command == "import":
                raise ValueError("已有成图，拒绝重复导入")
            if progress["status"] == "awaiting_visual_qa":
                last = progress["attempts"][-1]
                if _sha256(_resolve_job_path(root, last["outputPath"])) != last["outputSha256"]:
                    raise ValueError("已有成图哈希变化")
            return progress
        if task.get("mode") == "standalone-manual":
            from pipeline.cover_recovery import bound_input
            if bound_input(task_path, index)[3].get("封面"):
                raise ValueError("飞书已有封面，停止生成")
        elif _sha256(Path(item["sourcePhoto"])) != item["sourcePhotoSha256"]:
            raise ValueError("老师参考照片哈希变化")

        def save():
            state["updatedAt"] = _now()
            write_json(state_path, state)

        fresh = progress["status"] == "pending"
        if fresh and command != "import":
            exe = codex_image.check_login() if command == "run" else None
            attempt = _prepare(rt, root, item, progress)
            attempt["mode"] = "cli" if exe else "chat"
            save()
        elif progress["status"] == "awaiting_codex":
            attempt = progress["attempts"][-1]
        else:
            raise ValueError(f"当前状态不允许此操作：{progress['status']}")
        inputs = []
        for entry in attempt["preparedInputs"]:
            path = _resolve_job_path(root, entry["path"])
            if _sha256(path) != entry["sha256"]:
                raise ValueError("本次生图参考文件变化")
            inputs.append(path)
        output = _resolve_job_path(root, attempt["outputPath"])
        events = _resolve_job_path(root, attempt["eventsPath"])
        if command == "prepare" and attempt["mode"] == "chat":
            return {"index": index, "requestId": attempt["requestId"],
                    "tool": "image_gen", "referenced_image_paths": list(map(str, inputs)),
                    "prompt": attempt["prompt"]}
        try:
            if command == "import":
                if request_id != attempt["requestId"] or attempt["mode"] != "chat":
                    raise ValueError("请求编号或生成方式不匹配")
                source = image
            elif command == "run" and attempt["mode"] == "cli":
                if fresh:
                    source, thread = codex_image.generate(exe, attempt["prompt"], inputs, events)
                else:
                    source, thread = codex_image.recover(events)
                attempt["codexThreadId"] = thread
            else:
                raise ValueError("已有未完成的 Codex 请求，请沿用原生成方式恢复")
            _accept(rt, source, output, attempt, progress)
        except Exception as error:
            attempt["lastError"] = str(error)
            save()
            raise
        save()
        return progress


def main():
    config.ensure_utf8_stdout()
    rt = _runtime()
    if len(sys.argv) > 1 and sys.argv[1] in {"record-qa", "revise-prompt", "reference-crop", "status"}:
        return rt.main()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "prepare", "import"))
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--index", type=int)
    parser.add_argument("--image", type=Path)
    parser.add_argument("--request-id")
    args = parser.parse_args()
    if args.command == "import" and (args.index is None or not args.image or not args.request_id):
        parser.error("import 需要 --index、--image 和 --request-id")
    indexes = [args.index] if args.index is not None else [
        row["index"] for row in read_json(args.state)["items"]
        if row["status"] in {"pending", "awaiting_codex"}]
    results, errors = [], []
    for index in indexes:
        try:
            results.append(run_one(rt, args.task, args.state, index, args.command,
                                   image=args.image, request_id=args.request_id))
        except Exception as error:
            errors.append({"index": index, "error": str(error)})
    print(json.dumps({"results": results, "errors": errors}, ensure_ascii=False, indent=2))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
