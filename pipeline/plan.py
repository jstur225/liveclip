#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""人工选题收尾：按飞书表格勾选结果过滤 semantic-plan.json → selected-plan.json。

selected-plan.json 是「原样对象」子集（index 保留原序号），渲染环节只渲染它。

用法：
  python -m pipeline.plan --job b20260807_141530_3f2a [--review-json 1,3,5]
"""
import argparse
import sys

from .config import ensure_utf8_stdout
from .core.job import job_dir, require_stage, advance_stage, read_manifest
from .core.utils import read_json, write_json
from .ip_profiles import accounts_for_manifest
from .selection_status import is_selected_status


def filter_plan(batch_id: str, only: list = None) -> list:
    """按飞书选中或老师通过的行 join plan；only 用于调试直选。"""
    d = job_dir(batch_id)
    plan = read_json(d / "semantic-plan.json")
    rows = read_json(d / "feishu-rows.json").get("rows", [])
    selected_indexes = only if only is not None else [
        r["index"] for r in rows if is_selected_status(r.get("status"))
    ]
    by_index = {r["index"]: r for r in rows}
    selected = []
    for item in plan:
        if item["index"] in selected_indexes:
            row = by_index.get(item["index"], {})
            selected.append({
                **item,
                "reviewStatus": row.get("status", "待选"),
            })
    if not selected:
        raise SystemExit(f"批次 {batch_id} 没有选中任何选题（选中数=0），请先人工勾选。")
    return selected


def main() -> int:
    ensure_utf8_stdout()
    ap = argparse.ArgumentParser(description="人工选题收尾（过滤计划）")
    ap.add_argument("--job", required=True, help="batch-id")
    ap.add_argument("--review-json", default=None,
                    help="本地勾选文件 [{\"index\":1,\"selected\":true}]，调试用（跳过飞书回读）")
    args = ap.parse_args()

    require_stage(args.job, "awaiting_selection")
    d = job_dir(args.job)

    if args.review_json:
        import json
        from pathlib import Path
        reviews = json.loads(Path(args.review_json).read_text(encoding="utf-8"))
        rows = read_json(d / "feishu-rows.json").get("rows", [])
        sel = {r["index"] for r in reviews if r.get("selected")}
        for row in rows:
            row["status"] = "选中" if row["index"] in sel else "弃选"
        write_json(d / "feishu-rows.json", {"batchId": args.job, "rows": rows})
        print(f"[review-json] 本地勾选 {len(sel)} 条已写入 feishu-rows.json")

    selected = filter_plan(args.job)
    accounts = accounts_for_manifest(read_manifest(args.job))
    write_json(d / "selected-plan.json", selected)
    advance_stage(args.job, "selected", artifacts={
        "selectedPlan": "selected-plan.json",
        "selected": len(selected),
    })
    print(f"[完成] 选中 {len(selected)} 条 → selected-plan.json")
    for item in selected:
        tag = "、".join(a for a in (item.get("account") or []) if a in accounts)
        print(f"      {item['index']:>2}  {item['title']}  ｜{tag}")
    # 每号选中数（双号双计）；每号 15 条是用户目标，不足只提示不阻塞
    per_account = {a: 0 for a in accounts}
    for item in selected:
        for a in item.get("account") or []:
            if a in per_account:
                per_account[a] += 1
    print("      按账号（双号双计）：" + " / ".join(
        f"{a} {per_account[a]}" for a in accounts))
    if len(accounts) > 1 and any(v < 15 for v in per_account.values()):
        print("      ⚠️ 有账号选中 <15 条（目标每号 ≥15）；如需补齐请在表格补充勾选后重跑 plan")
    return 0


if __name__ == "__main__":
    sys.exit(main())
