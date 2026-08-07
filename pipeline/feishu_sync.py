#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""飞书多维表格选题审核台：init / push / pull / status。

表格结构（全局一张「选题表」，多批次共用，按「批次」列过滤）：
  批次(Text) / 序号(Number) / 标题(Text) / 核心观点(Text) / 时间轴(Text) /
  U编号区间(Text) / 重点词(Text) / 状态(SingleSelect: 待选|选中|弃选)

实现：裸 HTTP（urllib，零依赖）走开放平台 API，token 缓存到过期前 60s。
无飞书凭据时可用 --review-json 本地文件兜底（见 pull 说明），保证其余环节可先验证。

用法：
  python -m pipeline.feishu_sync init --base-token <token>
  python -m pipeline.feishu_sync push --job <batch-id>
  python -m pipeline.feishu_sync pull --job <batch-id> [--wait 30] [--poll-interval 30]
  python -m pipeline.feishu_sync pull --job <batch-id> --review-json review.json
  python -m pipeline.feishu_sync status --job <batch-id>
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request

from .config import (ROOT, FEISHU_APP_ID, FEISHU_APP_SECRET, FEISHU_BASE_TOKEN,
                     FEISHU_TABLE_ID, ensure_utf8_stdout, write_env_file)
from .core.job import job_dir, require_stage, advance_stage
from .core.utils import read_json, write_json

API_ROOT = "https://open.feishu.cn/open-apis"
TABLE_NAME = "选题表"

# 批次进度镜像表（manifest 状态 → 飞书，远程看进度）
BATCH_TABLE_NAME = "批次进度"
BATCH_FIELDS = [
    {"field_name": "批次", "type": 1},
    {"field_name": "环节", "type": 1},
    {"field_name": "状态", "type": 1},
    {"field_name": "进度", "type": 1},
    {"field_name": "更新时间", "type": 1},
    {"field_name": "说明", "type": 1},
]
BC_BATCH, BC_STAGE, BC_STATUS, BC_PROGRESS, BC_TS, BC_NOTE = (
    "批次", "环节", "状态", "进度", "更新时间", "说明")

# 列定义（常量单点，租户本地化只改这里）
# 定稿格式（用户 2026-08-07 拍板固定）：批次/序号/标题/来源/核心观点/内容/U编号区间/重点词/状态
FIELDS = [
    {"field_name": "批次", "type": 1},
    {"field_name": "序号", "type": 2},
    {"field_name": "标题", "type": 1},
    {"field_name": "来源", "type": 1},
    {"field_name": "核心观点", "type": 1},
    {"field_name": "内容", "type": 1},
    {"field_name": "U编号区间", "type": 1},
    {"field_name": "重点词", "type": 1},
    {"field_name": "状态", "type": 3,
     "property": {"options": [{"name": "待选"}, {"name": "选中"}, {"name": "弃选"}]}},
]
COL_INDEX = "序号"
COL_BATCH = "批次"
COL_STATUS = "状态"

STATUSES = {"待选", "选中", "弃选"}

# 常见错误码 → 人工修复指引
KNOWN_ERRORS = {
    99991672: "应用无权访问该多维表格：请确认应用已发布，且已在表格「分享/协作」中把应用加为协作者（可编辑）。",
    11404: "资源不存在：请检查 FEISHU_BASE_TOKEN / FEISHU_TABLE_ID 是否与表格 URL 一致。",
    1254001: "操作过于频繁，稍后重试。",
    1260: "无权操作：请检查应用权限是否已开通并发布。",
}


class FeishuError(RuntimeError):
    pass


_token_cache = {"token": None, "expire_at": 0.0}


def _tenant_token() -> str:
    if not (FEISHU_APP_ID and FEISHU_APP_SECRET):
        raise FeishuError(
            "缺少飞书凭据：请按 docs/feishu-setup.md 创建应用，把 App ID/Secret "
            "填进项目根 .env。"
        )
    if _token_cache["token"] and time.time() < _token_cache["expire_at"]:
        return _token_cache["token"]
    body = json.dumps({"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET}).encode()
    req = urllib.request.Request(
        f"{API_ROOT}/auth/v3/tenant_access_token/internal", data=body,
        headers={"Content-Type": "application/json"})
    data = _open(req)
    if data.get("code") != 0:
        raise FeishuError(f"获取 tenant_access_token 失败：{data.get('code')} {data.get('msg')}")
    _token_cache["token"] = data["tenant_access_token"]
    _token_cache["expire_at"] = time.time() + max(60, int(data.get("expire", 7200)) - 60)
    return _token_cache["token"]


def _open(req, retries=2):
    """发送请求并返回解析后的 JSON；网络错误重试 2 次。"""
    last = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as ex:
            try:
                body = json.loads(ex.read().decode("utf-8"))
                code, msg = body.get("code"), body.get("msg")
            except Exception:
                code, msg = ex.code, str(ex)
            raise FeishuError(f"飞书 HTTP {code} {msg}：{KNOWN_ERRORS.get(code, '')}")
        except Exception as ex:  # 网络抖动
            last = ex
            time.sleep(1.5 * (attempt + 1))
    raise FeishuError(f"飞书请求失败（已重试 {retries} 次）：{last}")


def _api(verb: str, path: str, body: dict = None):
    headers = {"Authorization": f"Bearer {_tenant_token()}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    else:
        data = None
    req = urllib.request.Request(f"{API_ROOT}{path}", data=data,
                                 headers=headers, method=verb.upper())
    result = _open(req)
    if result.get("code") != 0:
        hint = KNOWN_ERRORS.get(result.get("code"), "")
        raise FeishuError(f"飞书 {verb} {path} 失败：{result.get('code')} {result.get('msg')} {hint}")
    return result.get("data", {})


def _table_url() -> str:
    return f"https://feishu.cn/base/{FEISHU_BASE_TOKEN}"


# ---------------------------------------------------------------------------
# init：幂等建表/建字段，回写 .env
# ---------------------------------------------------------------------------
def cmd_init(base_token: str) -> int:
    global FEISHU_BASE_TOKEN
    if not FEISHU_APP_ID:
        raise SystemExit("请先按 docs/feishu-setup.md 创建应用并填 .env 的 FEISHU_APP_ID/SECRET。")
    if base_token:
        write_env_file(ROOT / ".env", {"FEISHU_BASE_TOKEN": base_token})
    from . import config
    config.load_dotenv()  # 刷新 config 全局（凭据可能刚写入）
    FEISHU_BASE_TOKEN = base_token or FEISHU_BASE_TOKEN
    if not FEISHU_BASE_TOKEN:
        raise SystemExit("缺少 base token：--base-token <token> 或 .env 的 FEISHU_BASE_TOKEN。")

    tables = _api("GET", f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables").get("items", [])
    table_id = next((t["table_id"] for t in tables if t.get("name") == TABLE_NAME), None)
    if table_id is None:
        body = {"table": {"name": TABLE_NAME, "fields": FIELDS}}
        table_id = _api("POST", f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables", body)["table_id"]
        print(f"[init] 已建表「{TABLE_NAME}」（table_id={table_id}）")
    else:
        existing = {f["field_name"] for f in
                    _api("GET", f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{table_id}/fields")
                    .get("items", [])}
        for field in FIELDS:
            if field["field_name"] not in existing:
                _api("POST",
                     f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{table_id}/fields",
                     {"field_name": field["field_name"], "type": field["type"],
                      **({"property": field["property"]} if field.get("property") else {})})
                print(f"[init] 补建字段：{field['field_name']}")
        print(f"[init] 表「{TABLE_NAME}」已存在，字段已对齐")

    write_env_file(ROOT / ".env", {"FEISHU_TABLE_ID": table_id})

    # 批次进度镜像表（幂等）
    from .config import FEISHU_BATCH_TABLE_ID
    batch_tid = FEISHU_BATCH_TABLE_ID
    if not batch_tid:
        batch_tid = next((t["table_id"] for t in tables if t.get("name") == BATCH_TABLE_NAME), None)
    if batch_tid is None:
        body = {"table": {"name": BATCH_TABLE_NAME, "fields": BATCH_FIELDS}}
        batch_tid = _api("POST", f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables", body)["table_id"]
        print(f"[init] 已建表「{BATCH_TABLE_NAME}」（table_id={batch_tid}）")
    else:
        existing = {f["field_name"] for f in
                    _api("GET", f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{batch_tid}/fields")
                    .get("items", [])}
        for field in BATCH_FIELDS:
            if field["field_name"] not in existing:
                _api("POST",
                     f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{batch_tid}/fields",
                     {"field_name": field["field_name"], "type": field["type"]})
        print(f"[init] 表「{BATCH_TABLE_NAME}」已存在，字段已对齐")
    write_env_file(ROOT / ".env", {"FEISHU_BATCH_TABLE_ID": batch_tid})
    print(f"[init] 完成。表格：{_table_url()}")
    return 0


# ---------------------------------------------------------------------------
# push：写选题行
# ---------------------------------------------------------------------------
def _record_fields(row: dict) -> dict:
    return {
        COL_BATCH: row.get("batchId", ""),
        COL_INDEX: int(row["index"]),
        "标题": row.get("title", ""),
        "来源": row.get("source", ""),
        "核心观点": row.get("coreViewpoint", ""),
        "内容": row.get("content", ""),
        "U编号区间": row.get("uRange", ""),
        "重点词": row.get("keywordsText", ""),
        COL_STATUS: row.get("status", "待选"),
    }


def _delete_batch_records(batch_id: str) -> int:
    """删除表格里该批次的所有行（--replace 重推用）。"""
    page_token = ""
    ids = []
    while True:
        path = f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{FEISHU_TABLE_ID}/records?page_size=500"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _api("GET", path)
        for rec in resp.get("items", []):
            if rec.get("fields", {}).get(COL_BATCH) == batch_id:
                ids.append(rec["record_id"])
        page_token = resp.get("data", {}).get("page_token", "")
        if not page_token:
            break
    if ids:
        _api("POST", f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{FEISHU_TABLE_ID}"
                     f"/records/batch_delete", {"records": ids})
    return len(ids)


def cmd_push(batch_id: str, replace: bool = False) -> int:
    require_stage(batch_id, "planned")
    d = job_dir(batch_id)
    data = read_json(d / "feishu-rows.json")
    rows = data["rows"]
    if not rows:
        raise SystemExit("feishu-rows.json 为空：请先运行 topics 环节。")

    from .core.job import read_manifest, update_manifest
    from .config import feishu_configured
    if not feishu_configured():
        print("[push] ⚠️ 未配置飞书凭据，仅本地标记（等待状态）；可用 --review-json 兜底勾选。")
        update_manifest(batch_id, stage="awaiting_selection", status="ok")
        return 0

    if replace:
        deleted = _delete_batch_records(batch_id)
        print(f"[push] --replace：删除旧行 {deleted} 条")

    records = [{"fields": _record_fields({**r, "batchId": batch_id})} for r in rows]
    resp = _api("POST",
                f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{FEISHU_TABLE_ID}/records/batch_create",
                {"records": records})
    created = resp.get("records", [])
    for row, rec in zip(rows, created):
        row["recordId"] = rec.get("record_id")
    write_json(d / "feishu-rows.json", {"batchId": batch_id, "rows": rows})
    if read_manifest(batch_id).get("stage") != "awaiting_selection":
        advance_stage(batch_id, "awaiting_selection")
    print(f"[push] 已写入 {len(created)} 行 → {_table_url()}")
    print("       请在飞书表格中把想要的选题「状态」改为「选中」，完成后告诉人工选题 agent。")
    return 0


# ---------------------------------------------------------------------------
# pull：读回勾选状态
# ---------------------------------------------------------------------------
def _apply_local_review(batch_id: str, review_path: str) -> list:
    """--review-json 兜底：本地文件 [{"index":1,"selected":true}] 模拟飞书勾选。"""
    d = job_dir(batch_id)
    reviews = json.loads(open(review_path, encoding="utf-8").read())
    data = read_json(d / "feishu-rows.json")
    sel = {r["index"] for r in reviews if r.get("selected")}
    for row in data["rows"]:
        row["status"] = "选中" if row["index"] in sel else "弃选"
    write_json(d / "feishu-rows.json", {"batchId": batch_id, "rows": data["rows"]})
    print(f"[pull][review-json] 本地勾选 {len(sel)} 条已应用")
    return data["rows"]


def _pull_feishu(batch_id: str) -> list:
    d = job_dir(batch_id)
    if not FEISHU_BASE_TOKEN or not FEISHU_TABLE_ID:
        raise SystemExit(
            "未配置 FEISHU_BASE_TOKEN/FEISHU_TABLE_ID：请先 init，或用 --review-json 兜底。")
    remote = {}
    page_token = ""
    while True:
        path = f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{FEISHU_TABLE_ID}/records?page_size=500"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _api("GET", path)
        for rec in resp.get("items", []):
            fields = rec.get("fields", {})
            if fields.get(COL_BATCH) != batch_id:
                continue
            idx = fields.get(COL_INDEX)
            remote[str(idx)] = {
                "status": fields.get(COL_STATUS, "待选"),
                "recordId": rec.get("record_id"),
            }
        page_token = resp.get("page_token", "")
        if not page_token:
            break
    data = read_json(d / "feishu-rows.json")
    for row in data["rows"]:
        info = remote.get(str(row["index"]))
        if info:
            row["status"] = info["status"]
            row["recordId"] = info["recordId"]
    write_json(d / "feishu-rows.json", {"batchId": batch_id, "rows": data["rows"]})
    return data["rows"]


_STATUS_TO_KEY = {"选中": "selected", "弃选": "rejected", "待选": "pending"}


def summarize(rows: list) -> dict:
    counts = {"selected": 0, "rejected": 0, "pending": 0}
    for r in rows:
        counts[_STATUS_TO_KEY.get(r["status"], "pending")] += 1
    return counts


def cmd_pull(batch_id: str, wait_min: float, poll_sec: float, review_path: str) -> int:
    require_stage(batch_id, "awaiting_selection")
    rows = _apply_local_review(batch_id, review_path) if review_path else None

    deadline = time.time() + wait_min * 60
    while True:
        if rows is None:
            rows = _pull_feishu(batch_id)
        summary = summarize(rows)
        print(f"[pull] 汇总：选中 {summary['selected']} / 弃选 {summary['rejected']} / "
              f"待选 {summary['pending']}")
        done = summary["selected"] >= 1 and summary["pending"] == 0
        if done or wait_min <= 0 or time.time() >= deadline:
            break
        if summary["pending"] > 0:
            print(f"      还有 {summary['pending']} 条待选，{poll_sec}s 后重试…")
            time.sleep(poll_sec)
            rows = None

    if summary["pending"] > 0:
        print("⚠️ 超时仍有待选条目；可继续 pull 或按当前选中集处理（见 agent 指引）。")
        return 2
    if summary["selected"] == 0:
        print("❌ 没有选中任何选题，请人工在表格里勾选后再 pull。")
        return 3
    return 0


# ---------------------------------------------------------------------------
# doc：把选题审阅稿写入飞书文档（docx API，审核台）
# ---------------------------------------------------------------------------
def _lines_to_blocks(lines: list) -> list:
    """审阅稿行 → docx block（heading1=3 / heading2=4 / paragraph text=2）。"""
    blocks = []
    for ln in lines:
        if not ln.strip():
            continue
        if ln.startswith("# "):
            blocks.append({"block_type": 3, "heading1": {
                "elements": [{"text_run": {"content": ln[2:]}}]}})
        elif ln.startswith("## "):
            blocks.append({"block_type": 4, "heading2": {
                "elements": [{"text_run": {"content": ln[3:]}}]}})
        else:
            blocks.append({"block_type": 2, "text": {
                "elements": [{"text_run": {"content": ln}}]}})
    return blocks


def _doc_page_block(doc_id: str) -> str:
    resp = _api("GET", f"/docx/v1/documents/{doc_id}/blocks")
    for b in resp.get("items", []):
        if b.get("block_type") == 1 and "page" in b:  # page 根块（block_type 1）
            return b["block_id"]
    raise FeishuError("未找到文档根块，无法写入。")


def cmd_doc(batch_id: str, doc_token: str, wipe: bool = False, create: bool = False) -> int:
    """把 选题审阅稿（逐句时间轴 + 重点词高亮）写入飞书文档——审稿阅读台。

    --create：无 --doc-token 时应用自建文档（POST /docx/v1/documents）后写入；
    指定文档非空时拒绝执行，防止误清已有内容；--wipe 显式确认才允许。
    """
    from .topics import build_review_blocks
    from .core.utils import read_json
    from .config import feishu_configured
    if not feishu_configured():
        raise SystemExit("未配置飞书凭据：doc 需要 FEISHU_APP_ID/SECRET。")

    d = job_dir(batch_id)
    plan = read_json(d / "semantic-plan.json")
    utterances = read_json(d / "semantic-source.json")["result"]["utterances"]
    blocks = build_review_blocks(plan, utterances, batch_id)
    if not blocks:
        raise SystemExit("审阅稿内容为空。")

    title = f"选题审阅稿：{batch_id}"
    created = False
    if not doc_token:
        if not create:
            raise SystemExit("需要 --doc-token <文档token>（空白文档 URL /docx/<token> 段）；或用 --create 自动建文档。")
        try:
            resp = _api("POST", "/docx/v1/documents", {"title": title})
            doc_token = (resp.get("document") or {}).get("document_id") or resp.get("document_id")
            created = bool(doc_token)
        except FeishuError as ex:
            raise SystemExit(
                f"自动创建文档失败（{ex}）。可手动新建空白飞书文档 → 分享设「组织内可编辑」→ "
                f"复制 URL 的 /docx/<token> 段再跑 --doc-token。")
        if not created:
            raise SystemExit("创建文档失败：响应无 document_id，请手动建文档后给 --doc-token。")
        print(f"[doc] 已自建文档 → {_doc_url(doc_token)}")

    # 1) 标题
    try:
        _api("PATCH", f"/docx/v1/documents/{doc_token}", {"title": title})
    except FeishuError as ex:
        print(f"⚠️ 标题更新失败（可忽略）：{ex}")

    # 2) 清空根块（非空且未带 --wipe 时拒绝）
    page = _doc_page_block(doc_token)
    children = _api("GET", f"/docx/v1/documents/{doc_token}/blocks/{page}/children?page_size=500")
    n = len(children.get("items", []))
    if n and not wipe:
        raise SystemExit(
            f"目标文档已有 {n} 个块，拒绝覆盖。确认要替换请加 --wipe，"
            f"或新建空白文档后重跑（建议：文档分享设「组织内可编辑」，应用即可读写）。")
    if n:
        # 批量删除：DELETE 方法（POST 会 404）；删除后紧随写入，失败即中断不半途
        _api("DELETE", f"/docx/v1/documents/{doc_token}/blocks/{page}/children/batch_delete",
             {"start_index": 0, "end_index": n})

    # 3) 分块写入（每批 50 块）
    for i in range(0, len(blocks), 50):
        _api("POST", f"/docx/v1/documents/{doc_token}/blocks/{page}/children",
             {"children": blocks[i:i + 50]})
    print(f"[doc] 已写入 {len(blocks)} 块 → {_doc_url(doc_token)}")
    print(f"      阅读台就绪：逐句时间轴全文 + 重点词黄色高亮；勾选请在飞书表格进行。")

    # 4) 记录文档 token 到 manifest artifacts（复核/重推复用）
    from .core.job import read_manifest, update_manifest
    mf = read_manifest(batch_id)
    update_manifest(batch_id, artifacts={
        **mf.get("artifacts", {}), "reviewDocUrl": _doc_url(doc_token)})
    return 0


def _doc_url(doc_token: str) -> str:
    return f"https://feishu.cn/docx/{doc_token}"


# ---------------------------------------------------------------------------
# mirror：manifest 状态 → 「批次进度」表（远程看进度）
# ---------------------------------------------------------------------------
def _note_of(mf: dict) -> str:
    arts = mf.get("artifacts") or {}
    parts = []
    if arts.get("utterances"):
        parts.append(f"{arts['utterances']} 句")
    if arts.get("topics"):
        parts.append(f"{arts['topics']} 选题")
    if arts.get("sanitized"):
        parts.append(f"替换 {arts['sanitized']} 处")
    if mf.get("error"):
        parts.append(f"错误：{mf['error'][:60]}")
    return "；".join(parts)


def cmd_mirror(batch_id: str, progress: str = "") -> int:
    """把 manifest 状态 upsert 到「批次进度」表（每行一个批次，幂等）。"""
    from .config import feishu_configured, FEISHU_BATCH_TABLE_ID
    from .core.job import read_manifest
    mf = read_manifest(batch_id)
    if not feishu_configured():
        print(f"[mirror] ⚠️ 未配置飞书，仅本地：{batch_id} stage={mf.get('stage')} 进度={progress or '-'}")
        return 0
    if not FEISHU_BATCH_TABLE_ID:
        raise SystemExit("缺少 FEISHU_BATCH_TABLE_ID：请先跑 init（幂等建「批次进度」表）。")
    path = f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{FEISHU_BATCH_TABLE_ID}/records"
    rec_id = ""
    page_token = ""
    while True:
        q = f"{path}?page_size=500" + (f"&page_token={page_token}" if page_token else "")
        resp = _api("GET", q)
        for rec in resp.get("items", []):
            if rec.get("fields", {}).get(BC_BATCH) == batch_id:
                rec_id = rec["record_id"]
                break
        if rec_id or not resp.get("page_token"):
            break
        page_token = resp.get("page_token")
    fields = {
        BC_BATCH: batch_id,
        BC_STAGE: mf.get("stage", ""),
        BC_STATUS: mf.get("status", ""),
        BC_PROGRESS: progress,
        BC_TS: time.strftime("%m-%d %H:%M:%S"),
        BC_NOTE: _note_of(mf),
    }
    if rec_id:
        _api("PUT", f"{path}/{rec_id}", {"fields": fields})
    else:
        _api("POST", f"{path}/batch_create", {"records": [{"fields": fields}]})
    print(f"[mirror] {batch_id} → {mf.get('stage')} 进度={progress or '-'}")
    return 0


def cmd_status(batch_id: str) -> int:
    d = job_dir(batch_id)
    rows = read_json(d / "feishu-rows.json").get("rows", [])
    summary = summarize(rows)
    print(f"[status] {batch_id}：共 {len(rows)} 行，"
          f"选中 {summary['selected']} / 弃选 {summary['rejected']} / 待选 {summary['pending']}")
    if FEISHU_BASE_TOKEN:
        print(f"表格：{_table_url()}")
    return 0


def main() -> int:
    ensure_utf8_stdout()
    ap = argparse.ArgumentParser(description="飞书多维表格选题审核台")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init", help="幂等建表/建字段并回写 .env")
    p_init.add_argument("--base-token", default="", help="多维表格 URL apps/<token>/base 段的 token")
    p_push = sub.add_parser("push", help="写选题行到表格")
    p_push.add_argument("--job", required=True)
    p_push.add_argument("--replace", action="store_true", help="先删该批次旧行再重写（格式迭代/重推）")
    p_pull = sub.add_parser("pull", help="读回勾选状态")
    p_pull.add_argument("--job", required=True)
    p_pull.add_argument("--wait", type=float, default=0, help="轮询等待分钟数（0=单次）")
    p_pull.add_argument("--poll-interval", type=float, default=30, help="轮询间隔秒")
    p_pull.add_argument("--review-json", default=None, help="本地勾选文件（跳过飞书）")
    p_status = sub.add_parser("status", help="只读汇总")
    p_status.add_argument("--job", required=True)
    p_mirror = sub.add_parser("mirror", help="manifest 状态镜像到「批次进度」表（远程看进度）")
    p_mirror.add_argument("--job", required=True)
    p_mirror.add_argument("--progress", default="", help="进度文本（如 45%），转写中定时上报用")
    p_doc = sub.add_parser("doc", help="把选题审阅稿写入飞书文档（阅读台：逐句时间轴 + 重点词高亮）")
    p_doc.add_argument("--job", required=True)
    p_doc.add_argument("--doc-token", default="", help="文档 URL /docx/<token> 段（缺省需 --create）")
    p_doc.add_argument("--create", action="store_true", help="应用自建文档（POST /docx/v1/documents）")
    p_doc.add_argument("--wipe", action="store_true", help="目标文档非空时也清空重写（危险）")
    args = ap.parse_args()

    if args.cmd == "init":
        return cmd_init(args.base_token)
    if args.cmd == "push":
        return cmd_push(args.job, args.replace)
    if args.cmd == "pull":
        return cmd_pull(args.job, args.wait, args.poll_interval, args.review_json)
    if args.cmd == "status":
        return cmd_status(args.job)
    if args.cmd == "mirror":
        return cmd_mirror(args.job, args.progress)
    if args.cmd == "doc":
        return cmd_doc(args.job, args.doc_token, wipe=args.wipe, create=args.create)
    return 1


if __name__ == "__main__":
    sys.exit(main())
