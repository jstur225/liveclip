#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""剪辑环节：调 newcut 渲染 selected-plan.json → jobs/<id>/out/ 成片。

渲染后校验 mp4 数 == 计划条数，缺一即报（绝不静默部分成功）。
--only 写 render-plan.json 调试子集；--diagnose 逐条渲染定位坏 clip。

用法：
  python -m pipeline.render --job b20260807_141530_3f2a
  python -m pipeline.render --job b20260807_141530_3f2a --only 1,3,5
  python -m pipeline.render --job b20260807_141530_3f2a --diagnose
"""
import argparse
import glob
import json
import os
import sys
import time
from pathlib import Path

from .config import NODE_EXE, ROOT, ensure_utf8_stdout
from .core.job import job_dir, require_stage, advance_stage, read_manifest
from .core.utils import read_json, write_json, run_cmd


def render_clip(video: str, source: str, plan: str, output: str) -> None:
    """单次 newcut render 调用（cwd=引擎根，形态与旧 bridge 一致）。"""
    cmd = [
        NODE_EXE, "scripts/newcut.mjs", "render",
        "--video", video,
        "--transcript", source,
        "--plan", plan,
        "--output", output,
    ]
    run_cmd(cmd, cwd=str(ROOT), timeout=30 * 60)


def main() -> int:
    ensure_utf8_stdout()
    ap = argparse.ArgumentParser(description="剪辑环节（newcut 渲染）")
    ap.add_argument("--job", required=True, help="batch-id")
    ap.add_argument("--only", default=None, help='调试子集："1,3,5"')
    ap.add_argument("--out", default=None, help="输出目录（默认 jobs/<id>/out）")
    ap.add_argument("--diagnose", action="store_true", help="逐条渲染定位坏 clip")
    args = ap.parse_args()

    require_stage(args.job, "selected")
    manifest = read_manifest(args.job)
    d = job_dir(args.job)
    out_dir = Path(args.out) if args.out else d / "out"
    source = d / "semantic-source.json"
    video = manifest["sourcePath"]

    plan = read_json(d / "selected-plan.json")
    if args.only:
        only = [int(x) for x in args.only.split(",")]
        plan = [item for item in plan if item["index"] in only]
        if not plan:
            raise SystemExit("--only 过滤后为空，请检查序号。")
    write_json(d / "render-plan.json", plan)
    print(f"[渲染] {args.job}：{len(plan)} 条 → {out_dir}")

    report = {"batchId": args.job, "renderedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
              "expected": len(plan), "rendered": [], "missing": [], "diagnose": None}
    t0 = time.time()

    if args.diagnose:
        diag_dir = out_dir / "render-diagnose"
        report["diagnose"] = str(diag_dir)
        for i, item in enumerate(plan):
            sub = diag_dir / f"clip-{item['index']}"
            sub_plan = sub / "plan.json"
            write_json(sub_plan, [item])
            print(f"      [诊断] 渲染 {item['index']} {item['title']} …")
            try:
                render_clip(video, str(source), str(sub_plan), str(sub))
                print(f"      ✅ {item['index']} 成功")
            except RuntimeError as ex:
                print(f"      ❌ {item['index']} 失败：{ex}")
                report["missing"].append({"index": item["index"], "title": item["title"], "error": str(ex)[:300]})
        write_json(d / "render-report.json", report)
        print("[诊断完成] 见 render-report.json；失败 clip 已列在 missing")
        return 1 if report["missing"] else 0

    try:
        render_clip(video, str(source), str(d / "render-plan.json"), str(out_dir))
    except RuntimeError:
        # 整批失败 → 提示用 --diagnose 逐条定位
        print("整批渲染失败，建议：python -m pipeline.render --job {} --diagnose".format(args.job))
        raise

    # 校验：mp4 数 == 计划条数（绝不静默部分成功）
    rendered_files = sorted(glob.glob(str(out_dir / "*.mp4")))
    rendered_indexes = {}
    for f in rendered_files:
        base = os.path.basename(f)
        try:
            idx = int(base.split("_", 1)[0])
        except ValueError:
            continue
        rendered_indexes[idx] = f
    expected_indexes = [item["index"] for item in plan]
    missing = [idx for idx in expected_indexes if idx not in rendered_indexes]
    report["rendered"] = [
        {"index": idx, "file": os.path.basename(f), "sizeBytes": os.path.getsize(f)}
        for idx, f in sorted(rendered_indexes.items())
    ]
    report["durationSec"] = round(time.time() - t0)
    write_json(d / "render-report.json", report)

    if missing:
        print(f"❌ 缺少 {len(missing)} 条成片：{missing}")
        for idx in missing:
            title = next((i["title"] for i in plan if i["index"] == idx), "?")
            print(f"      {idx}  {title} 未产出")
        return 1

    advance_stage(args.job, "rendered", artifacts={
        "out": "out",
        "renderReport": "render-report.json",
        "rendered": len(rendered_files),
    })
    print(f"[完成] {len(rendered_files)} 条成片（{report['durationSec']}s）→ {out_dir}")
    for item in plan:
        f = rendered_indexes.get(item["index"])
        if f:
            print(f"      {item['index']:>2}  {os.path.basename(f)}  {os.path.getsize(f) // 1024}KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
