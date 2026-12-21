#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""飞书多维表格选题审核台：init / push / pull / status。

表格结构（全局一张「选题表」，多批次共用，按「批次」列过滤）：
  批次(Text) / 序号(Number) / 标题(Text) / 视频号短标题(Text) / 视频号视频描述(Text) /
  核心观点(Text) / 时间轴(Text) /
  U编号区间(Text) / 素材类型(Text) / 适用账号(SingleSelect/MultiSelect) /
  状态(SingleSelect: 待选|选中|剪辑通过|老师通过|弃选|剪辑弃选|老师弃选|AI弃选)
  （重点词字段 2026-08-17 用户删除；keywords 仅用于字幕/阅读台高亮，不进表格）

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
from http.client import IncompleteRead
import inspect
import json
import os
from pathlib import PurePosixPath, PureWindowsPath
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

from .config import (ROOT, FEISHU_APP_ID, FEISHU_APP_SECRET, FEISHU_BASE_TOKEN,
                     FEISHU_TABLE_ID, ensure_utf8_stdout, write_env_file)
from .core.job import (advance_stage, job_dir, read_manifest, require_stage,
                       update_manifest)
from .core.utils import read_json, write_json
from .ip_profiles import (all_ip_names, accounts_for_manifest,
                          base_token_for_manifest, profile_from_manifest,
                          selection_table_id_for_manifest)
from .topics_local import (ACCOUNTS, HIGHLIGHT_PENDING_MARKER,
                           NO_HIGHLIGHT_MARKER)
from .review_presentation import REVIEW_FIELDS, ROW_FIELDS
from .selection_status import (KNOWN_STATUSES, SELECTED_STATUSES, PENDING_STATUSES,
                               REJECTED_STATUSES, is_selected_status)

API_ROOT = "https://open.feishu.cn/open-apis"
TABLE_NAME = "选题表｜陈安逸老师"

# 批次进度镜像表（manifest 状态 → 飞书，远程看进度）
BATCH_TABLE_NAME = "批次进度"
BATCH_FIELDS = [
    {"field_name": "批次", "type": 1},
    {"field_name": "IP老师", "type": 3,
     "property": {"options": [{"name": name} for name in all_ip_names()]}},
    {"field_name": "环节", "type": 1},
    {"field_name": "状态", "type": 1},
    {"field_name": "进度", "type": 1},
    {"field_name": "更新时间", "type": 1},
    {"field_name": "说明", "type": 1},
]
BC_BATCH, BC_IP, BC_STAGE, BC_STATUS, BC_PROGRESS, BC_TS, BC_NOTE = (
    "批次", "IP老师", "环节", "状态", "进度", "更新时间", "说明")

# 列定义（常量单点，租户本地化只改这里）。人工内容字段和
# 机器进度字段分开；回写时只增量更新指定字段。
FIELDS = [
    {"field_name": "批次", "type": 1},
    {"field_name": "IP老师", "type": 3,
     "property": {"options": [{"name": name} for name in all_ip_names()]}},
    {"field_name": "序号", "type": 2},
    {"field_name": "标题", "type": 1},
    {"field_name": "视频号短标题", "type": 1},
    {"field_name": "视频号视频描述", "type": 1},
    {"field_name": "来源", "type": 1},
    {"field_name": "核心观点", "type": 1},
    {"field_name": "内容", "type": 1},
    {"field_name": "U编号区间", "type": 1},
    {"field_name": "素材类型", "type": 1},
    {"field_name": "高光片段", "type": 1},
    {"field_name": "成片路径", "type": 1},
    {"field_name": "封面", "type": 17},
    {"field_name": "适用账号", "type": 4,
     # cmd_init owns the Chen Anyi table only.  Other IP tables keep their
     # account option sets isolated and are routed from the batch profile.
     "property": {"options": [
         {"name": "研究院星座号"}, {"name": "商学院商业号"},
     ]}},
    {"field_name": "状态", "type": 3,
     "property": {"options": [{"name": name} for name in (
         "待选", "选中", "剪辑通过", "老师通过", "弃选", "剪辑弃选", "老师弃选", "AI弃选")]}},
    {"field_name": "制作进度", "type": 3,
     "property": {"options": [{"name": name} for name in (
         "待老师选题", "待真人剪辑审字幕", "终稿校验中", "标题排版中",
         "视频渲染中", "视频已完成·封面暂停", "封面生成中", "结果回写中", "已完成",
         "未选中·不制作", "需人工处理")]}},
    {"field_name": "进度说明", "type": 1},
    *REVIEW_FIELDS,
    {"field_name": "ai字幕疑点", "type": 1},
]
COL_INDEX = "序号"
COL_BATCH = "批次"
COL_IP = "IP老师"
COL_STATUS = "状态"
COL_ACCOUNT = "适用账号"
COL_TITLE = "标题"
COL_SHORT_TITLE = "视频号短标题"
COL_VIDEO_DESCRIPTION = "视频号视频描述"
COL_CONTENT = "内容"
COL_MATERIAL_TYPE = "素材类型"
COL_HIGHLIGHT = "高光片段"
COL_RENDERED_PATH = "成片路径"
COL_PRODUCTION_PROGRESS = "制作进度"
COL_PROGRESS_NOTE = "进度说明"

PRODUCTION_PROGRESS = {
    "待老师选题", "待真人剪辑审字幕", "终稿校验中", "标题排版中",
    "视频渲染中", "视频已完成·封面暂停", "封面生成中", "结果回写中", "已完成",
    "未选中·不制作", "需人工处理",
}

STATUSES = KNOWN_STATUSES

# 常见错误码 → 人工修复指引
KNOWN_ERRORS = {
    99991672: "应用无权访问该多维表格：请确认应用已发布，且已在表格「分享/协作」中把应用加为协作者（可编辑）。",
    11404: "资源不存在：请检查 FEISHU_BASE_TOKEN / FEISHU_TABLE_ID 是否与表格 URL 一致。",
    1254001: "操作过于频繁，稍后重试。",
    1254607: "多维表格数据尚未就绪，读取操作会自动退避重试。",
    1260: "无权操作：请检查应用权限是否已开通并发布。",
}


class FeishuError(RuntimeError):
    pass


class FeishuApiError(FeishuError):
    """A structured Feishu response error whose code can drive safe retries."""

    def __init__(self, message: str, code: int | str | None = None, *,
                 http_status: int | None = None, transient: bool = False):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.transient = transient


class FeishuTransportError(FeishuError):
    def __init__(self, message: str, *, transient: bool,
                 permission_denied: bool = False):
        super().__init__(message)
        self.transient = transient
        self.permission_denied = permission_denied


READ_RETRY_CODES = {1254001, 1254607}
SERVER_FAILURE_HTTP_STATUSES = {500, 502, 503, 504}
READ_RETRY_HTTP_STATUSES = SERVER_FAILURE_HTTP_STATUSES | {429}
# A read now has a ~65s worst-case budget (4 x 12s plus 2s/5s/10s backoff),
# down from ~170s. Operators can tune the per-attempt timeout if needed.
READ_TIMEOUT_SECONDS = max(3, int(os.environ.get("FEISHU_READ_TIMEOUT_SECONDS", "12")))
WRITE_TIMEOUT_SECONDS = max(5, int(os.environ.get("FEISHU_WRITE_TIMEOUT_SECONDS", "30")))
READ_RETRY_DELAYS = (2.0, 5.0, 10.0)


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
    data = _request_json(req, retry_read=True)
    if data.get("code") != 0:
        raise FeishuError(f"获取 tenant_access_token 失败：{data.get('code')} {data.get('msg')}")
    _token_cache["token"] = data["tenant_access_token"]
    _token_cache["expire_at"] = time.time() + max(60, int(data.get("expire", 7200)) - 60)
    return _token_cache["token"]


def _open(req, *, timeout: int):
    """Send once. A lost response can follow an already committed write."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            if not isinstance(result, dict):
                raise ValueError("response is not a JSON object")
            return result
    except urllib.error.HTTPError as ex:
        try:
            body = json.loads(ex.read().decode("utf-8"))
            code, msg = body.get("code", ex.code), body.get("msg")
        except (ValueError, AttributeError, OSError, IncompleteRead):
            code, msg = ex.code, ex.reason
        raise FeishuApiError(f"飞书 HTTP {code} {msg}：{KNOWN_ERRORS.get(code, '')}",
                             code, http_status=ex.code) from None
    except (OSError, ValueError, IncompleteRead) as ex:
        reason = ex.reason if isinstance(ex, urllib.error.URLError) else ex
        transient = isinstance(reason, (TimeoutError, ConnectionError, IncompleteRead))
        if isinstance(reason, PermissionError):
            message = ("本机执行环境拒绝了飞书网络连接（PermissionError）；"
                       "请求未到达飞书，请在允许网络访问的执行环境中重试。")
        else:
            message = f"飞书请求未收到有效响应（{type(reason).__name__}）"
        raise FeishuTransportError(message,
                                  transient=transient,
                                  permission_denied=isinstance(reason, PermissionError)) from None


def _request_json(req, *, retry_read: bool):
    delays = READ_RETRY_DELAYS if retry_read else ()
    for attempt in range(len(delays) + 1):
        can_retry = attempt < len(delays)
        try:
            result = _open(
                req, timeout=READ_TIMEOUT_SECONDS if retry_read
                else WRITE_TIMEOUT_SECONDS)
        except FeishuTransportError as error:
            if not retry_read:
                if error.permission_denied:
                    raise
                raise FeishuError(f"飞书写入结果未知，需先核对远端记录。{error}") from None
            if not error.transient:
                raise
            if not can_retry:
                raise FeishuTransportError(f"{error}，已重试 {attempt} 次", transient=True) from None
        except FeishuApiError as error:
            if not retry_read and error.http_status in SERVER_FAILURE_HTTP_STATUSES:
                raise FeishuApiError(f"飞书写入结果未知，需先核对远端记录。{error}",
                                     error.code, http_status=error.http_status) from None
            retryable = (error.code in READ_RETRY_CODES
                         or error.http_status in READ_RETRY_HTTP_STATUSES)
            if not can_retry or not retryable:
                if retry_read and retryable:
                    raise FeishuApiError(
                        f"{error}，已重试 {attempt} 次", error.code,
                        http_status=error.http_status, transient=True) from None
                raise
        else:
            if not can_retry or result.get("code") not in READ_RETRY_CODES:
                return result
        time.sleep(delays[attempt])
    raise AssertionError("飞书请求退避循环意外结束")


def _api(verb: str, path: str, body: dict = None):
    headers = {"Authorization": f"Bearer {_tenant_token()}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    else:
        data = None
    method = verb.upper()
    req = urllib.request.Request(f"{API_ROOT}{path}", data=data, headers=headers, method=method)
    # The Base record search is a read-only POST. Never replay create, update or upload.
    read_only = method == "GET" or (method == "POST" and path.split("?", 1)[0].endswith("/records/search"))
    result = _request_json(req, retry_read=read_only)
    code = result.get("code")
    if code == 0:
        return result.get("data", {})
    hint = KNOWN_ERRORS.get(code, "")
    transient = (read_only and (
        code in READ_RETRY_CODES
        or result.get("http_status") in READ_RETRY_HTTP_STATUSES))
    raise FeishuApiError(f"飞书 {verb} {path} 失败：{code} {result.get('msg')} {hint}",
                         code, transient=transient)


def _target(batch_id: str | None = None) -> tuple[str, str, dict]:
    if batch_id:
        try:
            manifest = read_manifest(batch_id)
        except Exception as error:
            # Compatibility for isolated utility calls that do not own a job.
            # A real manifest that exists but is invalid must still fail.
            if (job_dir(batch_id) / "manifest.json").exists():
                raise
        else:
            profile = profile_from_manifest(manifest)
            return (base_token_for_manifest(manifest),
                    selection_table_id_for_manifest(manifest), profile)
    return FEISHU_BASE_TOKEN, FEISHU_TABLE_ID, {
        "id": "chen-anyi", "name": "陈安逸老师",
        "accounts": list(ACCOUNTS), "legacyDefault": True,
    }


def _table_url(batch_id: str | None = None) -> str:
    base_token, table_id, _ = _target(batch_id)
    if not base_token:
        return ""
    table = f"?table={table_id}" if table_id else ""
    return f"https://feishu.cn/base/{base_token}{table}"


# ---------------------------------------------------------------------------
# 附件上传
# ---------------------------------------------------------------------------
def upload_image_to_feishu(image_path: str, batch_id: str | None = None) -> str:
    """上传图片到飞书云空间，返回 file_token。

    Args:
        image_path: 本地图片路径

    Returns:
        file_token: 飞书文件 token，用于附件字段
    """
    import os
    if not os.path.exists(image_path):
        raise FeishuError(f"文件不存在: {image_path}")

    token = _tenant_token()
    base_token, _, _ = _target(batch_id)
    boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
    filename = os.path.basename(image_path)
    extension = os.path.splitext(filename)[1].lower()
    if extension in {".jpg", ".jpeg"}:
        file_type, content_type = "jpg", "image/jpeg"
    elif extension == ".png":
        file_type, content_type = "png", "image/png"
    else:
        raise FeishuError(f"封面附件只支持 JPG/PNG: {filename}")

    with open(image_path, "rb") as f:
        file_data = f.read()

    # 构建 multipart body
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file_type"\r\n\r\n'
        f"{file_type}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file_name"\r\n\r\n'
        f"{filename}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="parent_type"\r\n\r\n'
        f"bitable_file\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="parent_node"\r\n\r\n'
        f"{base_token}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="size"\r\n\r\n'
        f"{len(file_data)}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8") + file_data + f"\r\n--{boundary}--\r\n".encode("utf-8")

    req = urllib.request.Request(
        f"{API_ROOT}/drive/v1/medias/upload_all",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )

    resp = _request_json(req, retry_read=False)
    file_token = resp.get("data", {}).get("file_token")
    if not file_token:
        raise FeishuError(f"上传成功但未返回 file_token: {resp}")
    return file_token


def update_record_cover(record_id: str, file_token: str,
                        batch_id: str | None = None) -> bool:
    """更新记录的封面附件字段。

    Args:
        record_id: 记录 ID
        file_token: 飞书文件 token

    Returns:
        是否成功
    """
    body = {
        "fields": {
            "封面": [{"file_token": file_token}]
        }
    }
    base_token, table_id, _ = _target(batch_id)
    _api("PUT",
         f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/{record_id}",
         body)
    return True


def upload_cover_for_record(record_id: str, image_path: str,
                            batch_id: str | None = None) -> str:
    """上传封面图片并更新记录。

    Args:
        record_id: 记录 ID
        image_path: 本地图片路径

    Returns:
        file_token
    """
    file_token = upload_image_to_feishu(image_path, batch_id)
    update_record_cover(record_id, file_token, batch_id)
    return file_token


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
    table_ids = {table.get("table_id") for table in tables}
    configured_table_id = (config.FEISHU_CHEN_ANYI_TABLE_ID
                           or config.FEISHU_TABLE_ID)
    table_id = (configured_table_id
                if configured_table_id in table_ids else
                next((t["table_id"] for t in tables
                      if t.get("name") == TABLE_NAME), None))
    if table_id is None:
        body = {"table": {"name": TABLE_NAME, "fields": FIELDS}}
        table_id = _api("POST", f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables", body)["table_id"]
        print(f"[init] 已建表「{TABLE_NAME}」（table_id={table_id}）")
    else:
        remote_fields = {f["field_name"]: f for f in
                         _api("GET", f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{table_id}/fields")
                         .get("items", [])}
        for field in FIELDS:
            if field["field_name"] not in remote_fields:
                _api("POST",
                     f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{table_id}/fields",
                     {"field_name": field["field_name"], "type": field["type"],
                      **({"property": field["property"]} if field.get("property") else {})})
                print(f"[init] 补建字段：{field['field_name']}")
            elif field.get("property"):
                # 选项字段幂等对齐：缺选项就 PATCH 补（单选/多选通用）
                rf = remote_fields[field["field_name"]]
                remote_opts = {(o.get("name") or "") for o in
                               (rf.get("property") or {}).get("options", [])}
                want = {o["name"] for o in field["property"]["options"]}
                missing = want - remote_opts
                if missing:
                    merged = [{"name": n} for n in (remote_opts | want)]
                    _api("PATCH",
                         f"/bitable/v1/apps/{FEISHU_BASE_TOKEN}/tables/{table_id}/fields/{rf['field_id']}",
                         {"field_name": field["field_name"], "type": field["type"],
                          "property": {"options": merged}})
                    print(f"[init] 补全字段选项：{field['field_name']} +{'、'.join(sorted(missing))}")
        print(f"[init] 表「{TABLE_NAME}」已存在，字段已对齐")

    write_env_file(ROOT / ".env", {
        "FEISHU_TABLE_ID": table_id,
        "FEISHU_CHEN_ANYI_TABLE_ID": table_id,
    })

    # 批次进度镜像表（幂等）
    from .config import FEISHU_BATCH_TABLE_ID
    table_ids = {table.get("table_id") for table in tables}
    # 跨租户迁移时 .env 可能残留旧 Base 的 table_id。只有 ID 确实属于
    # 当前 Base 才复用，否则按固定表名重新发现，避免把旧 ID 拼到新 Base。
    batch_tid = (FEISHU_BATCH_TABLE_ID
                 if FEISHU_BATCH_TABLE_ID in table_ids else None)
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
def _record_fields(row: dict, batch_id: str | None = None, *, account_type: int = 4) -> dict:
    from .topic_rounds import record_batch_key
    _, _, profile = _target(batch_id)
    allowed_accounts = tuple(profile.get("accounts") or ACCOUNTS)
    accounts = [a for a in (row.get("account") or []) if a in allowed_accounts]
    if profile.get("accountStrategy") == "fixed":
        accounts = [allowed_accounts[0]]
    fields = {
        COL_BATCH: record_batch_key(batch_id or row.get("batchId", "")),
        COL_IP: profile.get("name", "陈安逸老师"),
        COL_INDEX: int(row["index"]),
        COL_TITLE: row.get("title", ""),
        COL_SHORT_TITLE: row.get("shortTitle", ""),
        COL_VIDEO_DESCRIPTION: row.get("videoDescription", ""),
        "来源": row.get("source", ""),
        "核心观点": row.get("coreViewpoint", ""),
        COL_CONTENT: row.get("content", ""),
        "U编号区间": row.get("uRange", ""),
        COL_MATERIAL_TYPE: row.get("materialType", ""),
        COL_HIGHLIGHT: row.get("highlightContent") or HIGHLIGHT_PENDING_MARKER,
        COL_RENDERED_PATH: row.get("renderedPath", ""),
        COL_STATUS: row.get("status", "待选"),
        COL_PRODUCTION_PROGRESS: row.get("productionProgress", "待老师选题"),
        COL_PROGRESS_NOTE: row.get("progressNote", "选题已生成，等待高光审核和老师选题"),
    }
    if account_type == 3:
        if len(accounts) > 1:
            raise FeishuError(f"D{row['index']} 的适用账号有多个值，目标表为单选")
        if accounts:
            fields[COL_ACCOUNT] = accounts[0]
    else:
        fields[COL_ACCOUNT] = accounts
    # Legacy rows must not clear AI columns or require a schema migration.
    if row.get("aiReviewVerdict"):
        fields.update({label: row[key] for key, label in ROW_FIELDS.items() if key in row})
    from .subtitle_recheck import COL_DOUBTS, ROW_KEY
    if ROW_KEY in row:
        fields[COL_DOUBTS] = row[ROW_KEY]
    return fields


def _selection_fields(base_token: str, table_id: str):
    page = ""
    while True:
        path = f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields?page_size=100"
        if page:
            from urllib.parse import quote
            path += "&page_token=" + quote(page, safe="")
        response = _api("GET", path)
        yield from response.get("items", [])
        page = response.get("page_token", "")
        if not response.get("has_more") or not page:
            return


def _account_field_type(fields) -> int:
    field_type = next((field.get("type") for field in fields if field["field_name"] == COL_ACCOUNT), None)
    if field_type not in (3, 4):
        raise FeishuError(f"{COL_ACCOUNT}必须是单选或多选字段")
    return field_type


def ensure_ai_rejected_status(base_token: str, table_id: str, fields: list[dict]) -> None:
    """Append the AI rejection option while preserving existing option IDs/colors."""
    field = next((item for item in fields if item["field_name"] == COL_STATUS), None)
    if not field or field.get("type") != 3:
        raise FeishuError("状态必须是单选字段，无法添加AI弃选选项")
    options = (field.get("property") or {}).get("options", [])
    if any(option.get("name") == "AI弃选" for option in options):
        return
    _api("PUT", f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields/{field['field_id']}",
         {"field_name": COL_STATUS, "type": 3,
          "property": {**(field.get("property") or {}),
                       "options": [*options, {"name": "AI弃选"}]}})


def require_subtitle_doubt_field(base_token: str, table_id: str) -> None:
    """Use the existing text field without changing any table schema."""
    from .subtitle_recheck import COL_DOUBTS
    for field in _selection_fields(base_token, table_id):
        if field["field_name"] == COL_DOUBTS:
            if field.get("type") != 1:
                raise FeishuError(f"{COL_DOUBTS}必须是文本字段")
            return
    raise FeishuError(f"选题表缺少已有的{COL_DOUBTS}文本字段")


def ensure_ai_review_fields(base_token: str, table_id: str, *, apply: bool = True) -> list[str]:
    """Add only missing review columns; refuse to alter existing field types/options."""
    fields = {field["field_name"]: field for field in _selection_fields(base_token, table_id)}
    missing = []
    for wanted in REVIEW_FIELDS:
        existing = fields.get(wanted["field_name"])
        if existing is None:
            missing.append(wanted["field_name"])
            continue
        if existing.get("type") != wanted["type"]:
            raise FeishuError(f"{wanted['field_name']} 已存在但字段类型不符；未更改任何已有类型")
        wanted_options = {item["name"] for item in wanted.get("property", {}).get("options", [])}
        actual_options = {item["name"] for item in (existing.get("property") or {}).get("options", [])}
        if not wanted_options <= actual_options:
            raise FeishuError(f"{wanted['field_name']} 已有选项不完整，请补齐后重试；未覆盖已有选项")
    if apply:
        for wanted in REVIEW_FIELDS:
            if wanted["field_name"] in missing:
                _api("POST", f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields", wanted)
    return missing


def cmd_ai_review_schema(apply: bool = False) -> int:
    from .ip_profiles import build_profile_snapshot
    results = []
    for ip in ("chen-anyi", "honglian", "feiyi"):
        profile = build_profile_snapshot(ip)
        target = profile["feishuTarget"]
        added = ensure_ai_review_fields(target["baseToken"], target["selectionTableId"], apply=apply)
        results.append({"ip": profile["name"], "applied": apply, "missingOrCreated": added})
    print(json.dumps(results, ensure_ascii=False))
    return 0


REVIEW_EXCEPTION_AUDIT = "topic-review-feishu-audit.json"


def review_exceptions_presented(batch_id: str, report: dict) -> bool:
    if not any(item["decision"] != "pass" for item in report["items"]):
        return True
    path = job_dir(batch_id) / REVIEW_EXCEPTION_AUDIT
    if not path.exists():
        return False
    from .config import feishu_configured
    from .isolated_agent import fingerprint
    audit = read_json(path)
    return (audit.get("reportFingerprint") == fingerprint(report)
            and audit.get("remote") is feishu_configured())


def _review_exception_records(batch_id: str, phase: str) -> dict:
    try:
        rows = fetch_remote_rows(batch_id)
    except FeishuError as error:
        raise FeishuError(f"飞书审核例外{phase}失败：{error}") from None
    records = {}
    for row in rows:
        index = int(row["index"])
        if index in records:
            raise FeishuError(f"飞书审核例外{phase}发现 D{index} 有重复记录")
        records[index] = row
    return records


def cmd_review_exceptions(batch_id: str) -> int:
    """Publish non-production candidates, including an all-rejected batch, idempotently."""
    from .config import feishu_configured
    from .isolated_agent import fingerprint
    from .review_presentation import exception_rows
    from .topic_review import load_report
    manifest = read_manifest(batch_id)
    if manifest.get("stage") != "topic_candidates":
        raise FeishuError("审核异常展示只能在标题与生产之前执行")
    report = load_report(batch_id)
    source = read_json(job_dir(batch_id) / "semantic-source.json")["result"]["utterances"]
    rows = exception_rows(manifest, report, source)
    write_json(job_dir(batch_id) / "topic-review-display-rows.json", {"batchId": batch_id, "rows": rows})
    records = {}
    if feishu_configured() and rows:
        base_token, table_id, _ = _target(batch_id)
        ensure_ai_review_fields(base_token, table_id)
        existing = _review_exception_records(batch_id, "写前查询")
        creates, updates = [], []
        missing = [row for row in rows if row["index"] not in existing]
        if any(row["status"] == "AI弃选" for row in rows):
            ensure_ai_rejected_status(base_token, table_id, list(_selection_fields(base_token, table_id)))
        if missing:
            fields = list(_selection_fields(base_token, table_id))
            account_type = _account_field_type(fields)
            creates = [{"fields": _record_fields(row, batch_id, account_type=account_type)} for row in missing]
        for row in rows:
            previous = existing.get(row["index"])
            if previous:
                # Rejected candidates always carry the explicit AI rejection status.
                fields = {label: row[key] for key, label in ROW_FIELDS.items()}
                if row["status"] == "AI弃选":
                    fields[COL_STATUS] = "AI弃选"
                updates.append({"record_id": previous["recordId"],
                    "fields": fields})
        for start in range(0, len(creates), 200):
            _api("POST", f"/bitable/v1/apps/{base_token}/tables/{table_id}/records/batch_create",
                 {"records": creates[start:start + 200]})
        if updates:
            _batch_update_for_job(updates, batch_id)
        after = _review_exception_records(batch_id, "写后回读")
        for row in rows:
            found = after.get(row["index"])
            if (not found or any(found.get(key) != row[key] for key in ROW_FIELDS)
                    or (row["status"] == "AI弃选" and found.get("status") != "AI弃选")):
                raise FeishuError(f"D{row['index']} AI审核字段写后回读不一致")
            records[str(row["index"])] = found["recordId"]
    write_json(job_dir(batch_id) / REVIEW_EXCEPTION_AUDIT, {
        "batchId": batch_id, "remote": feishu_configured(), "reportFingerprint": fingerprint(report),
        "count": len(rows), "records": records})
    print(f"[AI审核展示] 已保存 {len(rows)} 条非制作候选的结论与原因")
    return 0


def _delete_batch_records(batch_id: str) -> int:
    """删除表格里该批次的所有行（--replace 重推用）。"""
    base_token, table_id, _ = _target(batch_id)
    from .topic_rounds import record_batch_key
    key = record_batch_key(batch_id)
    page_token = ""
    ids = []
    while True:
        path = f"/bitable/v1/apps/{base_token}/tables/{table_id}/records?page_size=500"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _api("GET", path)
        for rec in resp.get("items", []):
            if _text_field(rec.get("fields", {}).get(COL_BATCH)) == key:
                ids.append(rec["record_id"])
        page_token = resp.get("data", {}).get("page_token", "")
        if not page_token:
            break
    if ids:
        _api("POST", f"/bitable/v1/apps/{base_token}/tables/{table_id}"
                     f"/records/batch_delete", {"records": ids})
    return len(ids)


def _publish_editor_rows(batch_id, records, table_path):
    """Recover a lost create response by matching the current round on Feishu."""
    from .core.execution_lock import execution_lock
    from .isolated_agent import fingerprint
    from .review_draft import fetch_records
    from .topic_rounds import record_batch_key
    root = job_dir(batch_id)
    receipt = root / ("v3-push-" + fingerprint(record_batch_key(batch_id))[:20] + ".json")
    expected = {int(r["fields"][COL_INDEX]):r["fields"] for r in records}
    if len(expected) != len(records):
        raise FeishuError("本轮选题序号重复")
    with execution_lock(receipt.with_suffix(".guard")):
        def read_back():
            found = {}
            for remote in fetch_records(batch_id):
                fields = remote["fields"]
                index = int(fields[COL_INDEX])
                if index not in expected:
                    continue  # A separate exception row can belong to this round.
                if index in found or any(_text_field(fields.get(k)) != _text_field(expected[index].get(k))
                                         for k in (COL_CONTENT, COL_TITLE, "U编号区间")):
                    raise FeishuError(f"D{index} 已有重复行或人工变更，保留现场")
                found[index] = remote
            return found

        found = read_back()
        if not found and not receipt.exists():
            write_json(receipt, {"requested":fingerprint(records)})
            _api("POST", f"{table_path}/records/batch_create", {"records":records})
            found = read_back()
        if set(found) != set(expected):
            raise FeishuError("飞书新增结果尚未完整回读，保留断点，禁止重复新增")
        return [found[i] for i in expected]


def cmd_push(batch_id: str, replace: bool = False) -> int:
    manifest = require_stage(batch_id, "planned")
    from .isolated_topics import enabled as isolated_enabled
    controller_admitted = None
    if isolated_enabled(manifest or {}):
        from .topic_review import require_plan_review, load_report, controller_selection
        require_plan_review(batch_id)
        controller_admitted = controller_selection(batch_id, load_report(batch_id))
        if controller_admitted and replace:
            raise FeishuError("总控待选必须沿用已有审核记录")
        from .config import feishu_configured
        if feishu_configured():
            base_token, table_id, _ = _target(batch_id)
            ensure_ai_review_fields(base_token, table_id)
            from .subtitle_recheck import enabled as recheck_enabled
            if recheck_enabled(manifest):
                require_subtitle_doubt_field(base_token, table_id)
    d = job_dir(batch_id)
    from .publish_text_policy import (
        PublishTextPolicyError,
        load_publish_lexicon,
        normalize_generated_plan_rows,
        record_job_policy_report,
    )
    data = read_json(d / "feishu-rows.json")
    from .topic_rounds import require_current_round
    require_current_round(read_manifest(batch_id), data)
    rows = data["rows"]
    if not rows:
        raise SystemExit("feishu-rows.json 为空：请先运行 topics 环节。")

    from .config import feishu_configured
    from .core import job as job_state
    invalidated = {
        "highlightSelectionAudit": None,
        "highlightSelectionCount": 0,
    }
    if not feishu_configured():
        print("[push] ⚠️ 未配置飞书凭据，仅本地标记（等待状态）；可用 --review-json 兜底勾选。")
        job_state.update_manifest(
            batch_id, stage="awaiting_selection", status="ok",
            artifacts=invalidated)
        return 0

    plan_path = d / "semantic-plan.json"
    plan = read_json(plan_path)
    require_current_round(read_manifest(batch_id), *plan)
    publish_lexicon = load_publish_lexicon()
    editor = (manifest.get("orchestration") or {}).get("workflowVersion") == "v3-fast"
    try:
        display_context = None
        if editor:
            from .v3_display import resolve
            display_context = resolve(batch_id, read_json(d / "semantic-source.json")["result"]["utterances"],
                                      snapshot=publish_lexicon)
        plan, rows, publish_changes = normalize_generated_plan_rows(
            plan, rows, publish_lexicon,
            display_context=display_context,
            approved_content_corrections=((manifest or {}).get(
                "publicationDisplayCorrections") or {}).get("changes", []))
    except PublishTextPolicyError as error:
        raise SystemExit(f"发布文案校验失败，未写入飞书：{error}") from None
    write_json(plan_path, plan)
    write_json(d / "feishu-rows.json", {**data, "batchId": batch_id, "rows": rows})
    record_job_policy_report(
        batch_id, publish_lexicon, stage="before_feishu_push",
        changes=publish_changes)

    base_token, table_id, profile = _target(batch_id)
    table_path = f"/bitable/v1/apps/{base_token}/tables/{table_id}"
    account_type = _account_field_type(_selection_fields(base_token, table_id))
    records = [{"fields": _record_fields({**r, "batchId": batch_id}, batch_id, account_type=account_type)}
               for r in rows]
    if editor and replace:
        raise FeishuError("V3 按批次回读已有记录，不允许替换人工记录")
    if replace:
        deleted = _delete_batch_records(batch_id)
        print(f"[push] --replace：删除旧行 {deleted} 条")

    if controller_admitted:
        row, = rows
        record_id = controller_admitted["recordId"]
        remote = _review_exception_records(batch_id, "总控待选写前").get(row["index"], {})
        if (remote.get("recordId") != record_id or remote.get("status") not in STATUSES
                or remote.get("renderedPath")):
            raise FeishuError("总控待选的飞书审核记录已变化")
        original, = read_json(d / "topic-review-display-rows.json")["rows"]
        fields = {}
        if remote["status"] in {"弃选", "AI弃选"}:
            fields[COL_STATUS] = row["status"]
        if not is_selected_status(remote["status"]):
            fields[COL_PRODUCTION_PROGRESS] = row["productionProgress"]
            fields[COL_PROGRESS_NOTE] = row["progressNote"]
        for key, column in (("title", COL_TITLE), ("shortTitle", COL_SHORT_TITLE),
                            ("videoDescription", COL_VIDEO_DESCRIPTION),
                            ("highlightContent", COL_HIGHLIGHT), ("aiSubtitleDoubts", "ai字幕疑点")):
            if row.get(key) and remote.get(key, "") == original.get(key, ""):
                fields[column] = row[key]
        if fields:
            _batch_update_for_job([{"record_id": record_id, "fields": fields}], batch_id)
        confirmed = _review_exception_records(batch_id, "总控待选回读").get(row["index"], {})
        if (confirmed.get("recordId") != record_id or confirmed.get("status") not in {"待选"} | SELECTED_STATUSES
                or (is_selected_status(remote["status"]) and confirmed["status"] != remote["status"])
                or confirmed.get("renderedPath")):
            raise FeishuError("总控待选写入后回读不一致")
        row["status"] = confirmed["status"]
        created = [{"record_id": record_id}]
    elif editor:
        created = _publish_editor_rows(batch_id, records, table_path)
    else:
        resp = _api("POST", f"{table_path}/records/batch_create", {"records": records})
        created = resp.get("records", [])
    ids = [rec.get("record_id") if isinstance(rec, dict) else None
           for rec in created] if isinstance(created, list) else []
    if (len(ids) != len(rows) or any(not isinstance(value, str) or not value for value in ids)
            or len(set(ids)) != len(ids)):
        raise FeishuError("飞书新增回执缺少完整且唯一的记录 ID，需先核对远端记录")
    for row, record_id in zip(rows, ids):
        row["recordId"] = record_id
    write_json(d / "feishu-rows.json", {**data, "batchId": batch_id, "rows": rows})
    # 重跑容忍：rendered 等已过 awaiting_selection 的批次重推时 advance 会抛"不能回退"，
    # 改为直接置回（与 topics.py 重跑容忍同款），未过则正常 advance
    from .core.job import STAGES as _S
    if _S.index(job_state.read_manifest(batch_id).get("stage", "created")) < _S.index("awaiting_selection"):
        advance_stage(batch_id, "awaiting_selection", artifacts=invalidated)
    else:
        job_state.update_manifest(
            batch_id, stage="awaiting_selection", status="ok", error=None,
            artifacts=invalidated)
    print(f"[push] 已写入 {len(created)} 行（{profile['name']}）→ {_table_url(batch_id)}")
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


def _text_field(value) -> str:
    """归一化飞书文本/多行文本字段，保留人工清空操作。"""
    if value is None:
        return ""
    if isinstance(value, list):
        return "".join(
            item.get("text", "") if isinstance(item, dict) else str(item)
            for item in value
        )
    if isinstance(value, dict):
        return str(value.get("text", ""))
    return str(value)


def fetch_remote_rows(batch_id: str | None = None, *, record_key: str | None = None) -> list[dict]:
    """读取飞书选题表记录；可按批次过滤，并归一化人工字段。"""
    base_token, table_id, profile = _target(batch_id)
    from .topic_rounds import record_batch_key
    key = record_key if record_key is not None else (record_batch_key(batch_id) if batch_id else None)
    if not base_token or not table_id:
        raise FeishuError("未配置 FEISHU_BASE_TOKEN/FEISHU_TABLE_ID")
    allowed_accounts = tuple(profile.get("accounts") or ACCOUNTS)
    require_ip = bool(batch_id and not profile.get("legacyDefault"))
    expected_ip = str(profile.get("name") or "")
    rows = []
    endpoint = f"/bitable/v1/apps/{base_token}/tables/{table_id}/records"
    params: dict[str, str | int] = {"page_size": 100 if key is not None else 500}
    if key is not None:
        params["filter"] = f"CurrentValue.[{COL_BATCH}] = {json.dumps(key, ensure_ascii=False)}"
    seen_page_tokens = set()
    while True:
        resp = _api("GET", f"{endpoint}?{urlencode(params)}")
        for rec in resp.get("items", []):
            fields = rec.get("fields") or {}
            if key is not None and _text_field(fields.get(COL_BATCH)) != key:
                continue
            remote_ip = fields.get(COL_IP)
            if require_ip and remote_ip != expected_ip:
                raise FeishuError(
                    f"批次 {batch_id} 的 IP老师应为“{expected_ip}”，"
                    f"飞书记录实际为“{remote_ip or '空'}”，拒绝跨 IP 读取")
            accounts = fields.get(COL_ACCOUNT) or []
            if isinstance(accounts, str):
                accounts = [accounts]
            rows.append({
                "index": fields.get(COL_INDEX),
                "batchId": batch_id or _text_field(fields.get(COL_BATCH)),
                "recordBatchKey": _text_field(fields.get(COL_BATCH)),
                "status": fields.get(COL_STATUS, "待选"),
                "recordId": rec.get("record_id"),
                "ipTeacher": remote_ip or expected_ip,
                "account": [a for a in accounts if a in allowed_accounts],
                "title": _text_field(fields.get(COL_TITLE)),
                "shortTitle": _text_field(fields.get(COL_SHORT_TITLE)),
                "videoDescription": _text_field(fields.get(COL_VIDEO_DESCRIPTION)),
                "content": _text_field(fields.get(COL_CONTENT)),
                "source": _text_field(fields.get("来源")),
                "uRange": _text_field(fields.get("U编号区间")),
                "materialType": _text_field(fields.get(COL_MATERIAL_TYPE)),
                "coreViewpoint": _text_field(fields.get("核心观点")),
                "highlightContent": _text_field(fields.get(COL_HIGHLIGHT)),
                "renderedPath": _text_field(fields.get(COL_RENDERED_PATH)),
                "cover": fields.get("封面") or [],
                "productionProgress": fields.get(COL_PRODUCTION_PROGRESS, ""),
                "progressNote": _text_field(fields.get(COL_PROGRESS_NOTE)),
                **({"aiSubtitleDoubts": _text_field(fields["ai字幕疑点"])}
                   if "ai字幕疑点" in fields else {}),
                **{key: _text_field(fields.get(label))
                   for key, label in ROW_FIELDS.items()},
            })
        page_token = resp.get("page_token", "")
        if not page_token:
            if resp.get("has_more"):
                raise FeishuError("飞书选题表返回了不完整的分页，缺少下一页标记")
            break
        if page_token in seen_page_tokens:
            raise FeishuError("飞书选题表返回了重复的分页标记")
        seen_page_tokens.add(page_token)
        params["page_token"] = page_token
    return rows


def batch_update_record_fields(updates: list[dict], *,
                               batch_id: str | None = None) -> None:
    """按 record_id 批量增量更新字段，不触碰未显式给出的列。"""
    if not updates:
        return
    base_token, table_id, _ = _target(batch_id)
    for start in range(0, len(updates), 500):
        chunk = updates[start:start + 500]
        _api("POST",
             f"/bitable/v1/apps/{base_token}/tables/{table_id}"
             "/records/batch_update",
              {"records": chunk})


def _batch_update_for_job(updates: list[dict], batch_id: str) -> None:
    """Call the routed writer while preserving old one-argument test/adapters."""
    parameters = inspect.signature(batch_update_record_fields).parameters
    if "batch_id" in parameters:
        batch_update_record_fields(updates, batch_id=batch_id)
    else:
        batch_update_record_fields(updates)


def update_production_progress(batch_id: str, status: str,
                               note: str = "", indexes: list[int] | None = None,
                               *, exclude_record_ids=None) -> int:
    """Incrementally update only production fields and verify remote readback."""
    if status not in PRODUCTION_PROGRESS:
        raise FeishuError(f"未知制作进度：{status}")
    wanted = set(indexes or [])
    rows = fetch_remote_rows(batch_id)
    indexed_rows = []
    for row in rows:
        try:
            index = int(row.get("index"))
        except (TypeError, ValueError):
            # 历史测试或人工残留行可能只有批次号、没有 D 序号。
            # 机器进度只属于可寻址的选题记录，不能因此中断所选项回写。
            continue
        indexed_rows.append((index, row))
    excluded = set(exclude_record_ids or [])
    targets = [row for index, row in indexed_rows
               if (not wanted or index in wanted) and row.get("recordId") not in excluded]
    if wanted:
        found = {index for index, _ in indexed_rows if index in wanted}
        missing = sorted(wanted - found)
        if missing:
            raise FeishuError(f"找不到制作进度目标：D{',D'.join(map(str, missing))}")
    updates = [{"record_id": row["recordId"], "fields": {
        COL_PRODUCTION_PROGRESS: status, COL_PROGRESS_NOTE: note,
    }} for row in targets]
    _batch_update_for_job(updates, batch_id)
    after = fetch_remote_rows(batch_id)
    by_index = {}
    for row in after:
        try:
            by_index[int(row.get("index"))] = row
        except (TypeError, ValueError):
            continue
    for row in targets:
        current = by_index.get(int(row["index"]), {})
        if (current.get("productionProgress") != status
                or current.get("progressNote") != note):
            raise FeishuError(f"D{row['index']} 制作进度写后回读不一致")
    return len(targets)


def freeze_selection(batch_id: str, *, include_records=False):
    """Lock current legacy work; leave pending and independent task rows alone."""
    from .render_tasks import protected_record_ids
    protected = protected_record_ids(batch_id)
    rows = fetch_remote_rows(batch_id)
    if any(is_selected_status(row.get("status")) and row.get("aiReviewVerdict") in {"淘汰", "需人工判断"}
           for row in rows if row.get("recordId") not in protected):
        raise FeishuError("尚未通过AI审核的例外项不能自动纳入本轮制作")
    selected = sorted(int(row["index"]) for row in rows
                      if is_selected_status(row.get("status")) and row.get("recordId") not in protected)
    if not selected:
        raise FeishuError("没有任何已选中选题，不能冻结批次")
    from .formal_v2 import require_uploaded
    require_uploaded(read_manifest(batch_id), [str(row.get("recordId") or "") for row in rows
                     if int(row["index"]) in selected and row.get("recordId") not in protected])
    updates = []
    for row in rows:
        is_selected = int(row["index"]) in selected
        if row.get("recordId") in protected:
            continue
        if row.get("aiReviewVerdict") == "需人工判断" and row.get("status") == "待选":
            updates.append({"record_id": row["recordId"], "fields": {
                COL_PRODUCTION_PROGRESS: "需人工处理", COL_PROGRESS_NOTE: "AI审核需人工判断，未纳入本轮制作"}})
            continue
        if not is_selected:
            continue
        fields = {
            COL_PRODUCTION_PROGRESS: "待真人剪辑审字幕",
            COL_PROGRESS_NOTE: "选题已锁定，等待真人精修字幕",
        }
        updates.append({"record_id": row["recordId"], "fields": fields})
    _batch_update_for_job(updates, batch_id)
    after = fetch_remote_rows(batch_id)
    updated_ids = {item["record_id"] for item in updates}
    if not updated_ids <= {row.get("recordId") for row in after}:
        raise FeishuError("选题制作进度写后回读缺少记录")
    for row in after:
        if row.get("recordId") not in updated_ids:
            continue
        index = int(row["index"])
        if index in selected:
            if row.get("productionProgress") != "待真人剪辑审字幕":
                raise FeishuError(f"D{index} 选中状态回读不一致")
        elif row.get("aiReviewVerdict") == "需人工判断" and row.get("status") == "待选":
            if row.get("productionProgress") != "需人工处理":
                raise FeishuError(f"D{index} 人工判断标记回读不一致")
    if include_records:
        record_ids = [str(row.get("recordId") or "") for row in rows
                      if int(row["index"]) in selected and row.get("recordId") not in protected]
        if any(not value for value in record_ids) or len(record_ids) != len(set(record_ids)):
            raise FeishuError("锁定选题缺少唯一 record-id，拒绝进入字幕回读")
        return {"indexes": selected, "recordIds": record_ids}
    return selected


def _highlight_text_from_hook(row: dict, plan_item: dict,
                              utterances: list[dict]) -> str:
    hook = plan_item.get("hook")
    if not hook:
        return NO_HIGHLIGHT_MARKER
    if "quote" in hook:
        from .clip_hooks import highlight_text
        return highlight_text(hook, utterances)
    start = int(hook["startUtteranceIndex"])
    end = int(hook["endUtteranceIndex"])
    approved_by_timestamp = {}
    for line in str(row.get("content") or "").splitlines():
        if line.startswith("[") and "]" in line:
            timestamp, text = line[1:].split("]", 1)
            approved_by_timestamp.setdefault(timestamp.strip(), []).append(text.strip())
    lines = []
    for utterance in utterances[start:end + 1]:
        seconds = max(0, int(utterance.get("start_time", 0)) // 1000)
        stamp = f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
        candidates = approved_by_timestamp.get(stamp) or []
        text = candidates.pop(0) if candidates else str(utterance.get("text") or "").strip()
        lines.append(f"[{stamp}] {text}")
    return "\n".join(lines)


def _backfill_highlights(batch_id: str) -> tuple[list[dict], list[dict]]:
    """历史迁移辅助；新批次必须使用独立高光 Agent。"""
    directory = job_dir(batch_id)
    data = read_json(directory / "feishu-rows.json") or {}
    local_rows = data.get("rows", [])
    remote_rows = fetch_remote_rows(batch_id)
    remote_by_id = {str(row.get("recordId") or ""): row for row in remote_rows}
    if (not local_rows or len(local_rows) != len(remote_rows)
            or any(str(row.get("recordId") or "") not in remote_by_id
                   for row in local_rows)):
        raise FeishuError("本地记录无法与飞书唯一对应，停止历史高光迁移")
    plan = read_json(directory / "semantic-plan.json") or []
    selection = read_json(directory / "highlight-selection.json") or {}
    selection_by_index = {
        int(item["index"]): item.get("hook")
        for item in selection.get("items", [])
    }
    source = read_json(directory / "semantic-source.json") or {}
    utterances = ((source.get("result") or {}).get("utterances") or [])
    plan_by_index = {int(item["index"]): item for item in plan}
    updates = []
    for row in local_rows:
        index = int(row["index"])
        remote = remote_by_id[str(row["recordId"])]
        plan_item = dict(plan_by_index[index])
        if index in selection_by_index:
            plan_item["hook"] = selection_by_index[index]
        highlight = _highlight_text_from_hook(
            remote, plan_item, utterances)
        updates.append({
            "record_id": str(row["recordId"]),
            "fields": {COL_HIGHLIGHT: highlight, "核心观点": ""},
        })
        row.pop("coreViewpoint", None)
        row["highlightContent"] = highlight
    return updates, local_rows


def cmd_backfill_review_fields(batch_id: str, apply: bool = False) -> int:
    manifest = read_manifest(batch_id)
    if (manifest.get("artifacts") or {}).get("highlightSelectionAudit"):
        raise FeishuError("独立高光 Agent 已完成，禁止再用旧 backfill 覆盖")
    remote = fetch_remote_rows(batch_id)
    if any(row.get("highlightContent") == HIGHLIGHT_PENDING_MARKER for row in remote):
        raise FeishuError("新流程待审核标记存在，禁止使用旧 backfill")
    updates, rows = _backfill_highlights(batch_id)
    if apply:
        _batch_update_for_job(updates, batch_id)
        write_json(job_dir(batch_id) / "feishu-rows.json",
                   {"batchId": batch_id, "rows": rows})
    return 0


def write_rendered_paths(batch_id: str, items: list[dict], *, record_key=None,
                         expected_fingerprint=None) -> None:
    """只回写本机绝对成片路径，并在写后逐条回读核验。"""
    kwargs = {"record_key": record_key} if record_key is not None else {}
    remote = fetch_remote_rows(batch_id, **kwargs)
    if expected_fingerprint is not None:
        from .render_tasks import _targets
        from .subtitle_reader import readback_fingerprint
        wanted_records = [str(item["recordId"]) for item in items]
        if readback_fingerprint(_targets(remote, wanted_records)) != expected_fingerprint:
            raise FeishuError("成片路径回写前人工终稿已变化，拒绝回写")
    by_index = {int(row["index"]): row for row in remote}
    updates = []
    expected = {}
    for item in items:
        path = str(item.get("path") or "").replace("\\", "/")
        pure = PureWindowsPath(path)
        if (not pure.is_absolute() or ".." in pure.parts or not pure.parts):
            raise FeishuError(f"成片路径必须是本机绝对路径：{path}")
        index = int(item["index"])
        row = by_index.get(index)
        if not row or str(row.get("recordId")) != str(item.get("recordId")):
            raise FeishuError(f"D{index} 无法与飞书唯一对应")
        if row.get("renderedPath") != path:
            updates.append({"record_id": row["recordId"],
                            "fields": {COL_RENDERED_PATH: path}})
        expected[row["recordId"]] = path
    if updates:
        _batch_update_for_job(updates, batch_id)
    verified_rows = fetch_remote_rows(batch_id, **kwargs)
    if expected_fingerprint is not None:
        if readback_fingerprint(_targets(verified_rows, wanted_records)) != expected_fingerprint:
            raise FeishuError("成片路径回写期间人工终稿发生变化，结果需重新审核")
    verified = {row["recordId"]: row for row in verified_rows}
    for record_id, path in expected.items():
        if verified.get(record_id, {}).get("renderedPath") != path:
            raise FeishuError(f"成片路径写后回读不一致：{record_id}")


def _pull_feishu(batch_id: str) -> list:
    d = job_dir(batch_id)
    base_token, table_id, _ = _target(batch_id)
    if not base_token or not table_id:
        raise SystemExit(
            "未配置 FEISHU_BASE_TOKEN/FEISHU_TABLE_ID：请先 init，或用 --review-json 兜底。")
    # 统一走完整字段读取器，避免正式回读与高光 Agent 使用两套字段清单。
    remote = fetch_remote_rows(batch_id)

    data = read_json(d / "feishu-rows.json") or {}
    rows = data.get("rows", [])
    matched = set()       # 已配对的本地行 id
    matched_rid = set()   # 已配对的远程 recordId

    # 1) 优先按 recordId 精确匹配（重复 index 时唯一可靠——修复 9048 丢勾选 bug）
    by_rid = {}
    for row in rows:
        if row.get("recordId"):
            by_rid.setdefault(row["recordId"], []).append(row)
    for info in remote:
        for row in by_rid.get(info["recordId"], []):
            if id(row) not in matched:
                row["status"] = info["status"]
                row["account"] = info["account"]  # 适用账号读回：尊重人工在表格里的修改
                # 人工标题/内容允许被清空；必须原样读回，不能因空值保留本地旧稿。
                row["title"] = info["title"]
                row["shortTitle"] = info["shortTitle"]
                row["videoDescription"] = info["videoDescription"]
                row["content"] = info["content"]
                row["highlightContent"] = info["highlightContent"]
                matched.add(id(row))
                matched_rid.add(info["recordId"])
                break

    # 2) 兜底：本地行无 recordId（首轮 pull）时，按 index 顺序一一配对
    #    （push 与 GET 均保序，重复 index 的两行也能正确对位）
    for info in remote:
        if info["recordId"] in matched_rid:
            continue
        candidates = [row for row in rows
                      if str(row.get("index")) == str(info["index"])
                      and id(row) not in matched]
        if candidates:
            row = candidates[0]
            row["status"] = info["status"]
            row["account"] = info["account"]
            row["recordId"] = info["recordId"]
            row["title"] = info["title"]
            row["shortTitle"] = info["shortTitle"]
            row["videoDescription"] = info["videoDescription"]
            row["content"] = info["content"]
            row["highlightContent"] = info["highlightContent"]
            matched.add(id(row))
            matched_rid.add(info["recordId"])

    if len(matched) != len(rows) or len(matched_rid) != len(remote):
        raise FeishuError(
            f"飞书回读行无法一一对应：本地 {len(rows)} 行/匹配 {len(matched)}，"
            f"远程 {len(remote)} 行/匹配 {len(matched_rid)}。请勿增删整条记录；"
            "只修改标题、视频号短标题、视频号视频描述、内容、高光片段、账号和状态。")

    write_json(d / "feishu-rows.json", {"batchId": batch_id, "rows": rows})
    return rows


_STATUS_TO_KEY = {**{status: "selected" for status in SELECTED_STATUSES},
                  **{status: "rejected" for status in REJECTED_STATUSES},
                  **{status: "pending" for status in PENDING_STATUSES}}


def summarize(rows: list, accounts: tuple[str, ...] | list[str] | None = None) -> dict:
    """汇总：状态计数 + 按账号的选中计数（双号条目两个号都计入）。

    返回 dict 顶层保留 selected/rejected/pending 原键（兼容旧调用），
    新增 accounts = {"selected": {账号: 数}, "bothSelected": 双号选中条数}。
    """
    counts = {"selected": 0, "rejected": 0, "pending": 0}
    account_names = tuple(accounts or ACCOUNTS)
    account_counts = {a: 0 for a in account_names}
    both_selected = 0
    for r in rows:
        key = _STATUS_TO_KEY.get(r["status"], "pending")
        counts[key] += 1
        if key == "selected":
            acc = set(r.get("account") or []) & set(account_names)
            if len(acc) >= 2:
                both_selected += 1
            for a in acc:
                account_counts[a] += 1
    counts["accounts"] = {"selected": account_counts, "bothSelected": both_selected}
    return counts


def summary_line(summary: dict) -> str:
    """汇总单行文本（含账号维度，双号双计）。"""
    line = (f"选中 {summary['selected']} / 弃选 {summary['rejected']} / "
            f"待选 {summary['pending']}")
    acc = summary.get("accounts") or {}
    sel = acc.get("selected") or {}
    if sel:
        parts = [f"{a} {count}" for a, count in sel.items()]
        if acc.get("bothSelected"):
            parts.append(f"双号 {acc['bothSelected']}")
        line += "｜按账号：" + " / ".join(parts)
    return line


def cmd_pull(batch_id: str, wait_min: float, poll_sec: float, review_path: str) -> int:
    require_stage(batch_id, "awaiting_selection")
    rows = _apply_local_review(batch_id, review_path) if review_path else None

    deadline = time.time() + wait_min * 60
    while True:
        if rows is None:
            rows = _pull_feishu(batch_id)
        summary = summarize(rows)
        print(f"[pull] 汇总：{summary_line(summary)}")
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


def cmd_doc(batch_id: str, doc_token: str, wipe: bool = False, create: bool = False,
            by_account: bool = False) -> int:
    """把 选题审阅稿（逐句时间轴 + 重点词高亮）写入飞书文档——审稿阅读台。

    --create：无 --doc-token 时应用自建文档（POST /docx/v1/documents）后写入；
    指定文档非空时拒绝执行，防止误清已有内容；--wipe 显式确认才允许。
    --by-account：按适用账号分 2 批（研究院星座号 / 商学院商业号）排版，自建新文档写入。
    """
    from .topics_local import build_review_blocks, build_review_blocks_by_account
    from .core.utils import read_json
    from .config import feishu_configured
    if not feishu_configured():
        raise SystemExit("未配置飞书凭据：doc 需要 FEISHU_APP_ID/SECRET。")

    d = job_dir(batch_id)
    plan = read_json(d / "semantic-plan.json")
    utterances = read_json(d / "semantic-source.json")["result"]["utterances"]
    if by_account:
        blocks = build_review_blocks_by_account(plan, utterances, batch_id)
    else:
        blocks = build_review_blocks(plan, utterances, batch_id)
    if not blocks:
        raise SystemExit("审阅稿内容为空。")

    title = f"选题审阅稿（按账号分 2 批）：{batch_id}" if by_account else f"选题审阅稿：{batch_id}"
    created = False
    if not doc_token:
        if not create and not by_account:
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
        # 自建文档在应用空间，默认只有应用能访问——自动设「组织内所有人可编辑」，
        # 否则用户打不开（2026-08-17 用户反馈无权限）。写入用户自带文档时跳过。
        try:
            _api("PATCH", f"/drive/v1/permissions/{doc_token}/public?type=docx",
                 {"link_share_entity": "tenant_editable", "comment_entity": "anyone_can_edit"})
            print("[doc] 分享已设：组织内所有人可编辑")
        except FeishuError as ex:
            print(f"⚠️ 分享设置失败（{ex}）——文档可能仍无法打开，可在文档「分享」手动设企业内可编辑")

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
    print(f"      阅读台就绪：逐句时间轴全文（关键词高亮已去掉，2026-08-17）；勾选请在飞书表格进行。")

    # 4) 记录文档 token 到 manifest artifacts（复核/重推复用；按账号版不覆盖平铺阅读台）
    from .core.job import read_manifest, update_manifest
    mf = read_manifest(batch_id)
    key = "reviewDocGrouped" if by_account else "reviewDocUrl"
    update_manifest(batch_id, artifacts={
        **mf.get("artifacts", {}), key: _doc_url(doc_token)})
    return 0


def _doc_url(doc_token: str) -> str:
    return f"https://feishu.cn/docx/{doc_token}"


# ---------------------------------------------------------------------------
# mirror：manifest 状态 → 「批次进度」表（远程看进度）
# ---------------------------------------------------------------------------
def _note_of(mf: dict) -> str:
    arts = mf.get("artifacts") or {}
    parts = []
    if mf.get("closure"):
        parts.append(str(mf["closure"].get("reason") or "历史状态已收尾"))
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
    profile = profile_from_manifest(mf)
    if not feishu_configured():
        print(f"[mirror] ⚠️ 未配置飞书，仅本地：{batch_id} stage={mf.get('stage')} 进度={progress or '-'}")
        return 0
    if not FEISHU_BATCH_TABLE_ID:
        raise SystemExit("缺少 FEISHU_BATCH_TABLE_ID：请先跑 init（幂等建「批次进度」表）。")
    target = profile.get("feishuTarget") or {}
    base_token = str(target.get("baseToken") or FEISHU_BASE_TOKEN)
    batch_table_id = str(target.get("batchTableId") or FEISHU_BATCH_TABLE_ID)
    path = f"/bitable/v1/apps/{base_token}/tables/{batch_table_id}/records"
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
    orchestration = mf.get("orchestration") or {}
    machine_state = orchestration.get("state") or mf.get("stage", "")
    fields = {
        BC_BATCH: batch_id,
        BC_IP: profile["name"],
        BC_STAGE: machine_state,
        BC_STATUS: mf.get("status", ""),
        BC_PROGRESS: progress,
        BC_TS: time.strftime("%m-%d %H:%M:%S"),
        BC_NOTE: _note_of(mf),
    }
    if rec_id:
        _api("PUT", f"{path}/{rec_id}", {"fields": fields})
    else:
        _api("POST", f"{path}/batch_create", {"records": [{"fields": fields}]})
    print(f"[mirror] {batch_id} → {machine_state} 进度={progress or '-'}")
    return 0


def cmd_status(batch_id: str) -> int:
    d = job_dir(batch_id)
    rows = read_json(d / "feishu-rows.json").get("rows", [])
    summary = summarize(rows, accounts_for_manifest(read_manifest(batch_id)))
    print(f"[status] {batch_id}：共 {len(rows)} 行，{summary_line(summary)}")
    if FEISHU_BASE_TOKEN:
        print(f"表格：{_table_url(batch_id)}")
    return 0


def cmd_upload_cover(batch_id: str, index: int, image_path: str) -> int:
    """上传封面图片到表格的对应记录。

    Args:
        batch_id: 批次 ID
        index: 选题序号
        image_path: 封面图片路径

    Returns:
        0=成功, 1=失败
    """
    import os
    if not os.path.exists(image_path):
        print(f"❌ 图片不存在: {image_path}")
        return 1

    # 查找对应记录
    base_token, table_id, _ = _target(batch_id)
    records = _api("GET",
                   f"/bitable/v1/apps/{base_token}/tables/{table_id}/records?page_size=500") \
        .get("items", [])

    target_record = None
    for r in records:
        fields = r.get("fields", {})
        if fields.get("批次") == batch_id and fields.get("序号") == index:
            target_record = r
            break

    if not target_record:
        print(f"❌ 找不到批次={batch_id}, 序号={index} 的记录")
        return 1

    record_id = target_record["record_id"]
    title = target_record.get("fields", {}).get("标题", "?")
    print(f"上传封面: {title} (record_id={record_id})")

    try:
        file_token = upload_cover_for_record(record_id, image_path, batch_id)
        print(f"✅ 上传成功! file_token: {file_token}")
        return 0
    except Exception as e:
        print(f"❌ 上传失败: {e}")
        return 1


def main() -> int:
    ensure_utf8_stdout()
    ap = argparse.ArgumentParser(description="飞书多维表格选题审核台")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init", help="幂等建表/建字段并回写 .env")
    p_init.add_argument("--base-token", default="", help="多维表格 URL apps/<token>/base 段的 token")
    p_push = sub.add_parser("push", help="写选题行到表格")
    p_push.add_argument("--job", required=True)
    p_push.add_argument("--replace", action="store_true", help="先删该批次旧行再重写（格式迭代/重推）")
    p_ai_schema = sub.add_parser("review-schema", help="只补建三个IP表的AI审核字段，不改已有类型")
    p_ai_schema.add_argument("--apply", action="store_true")
    p_ai_display = sub.add_parser("review-exceptions", help="展示淘汰与需人工判断的候选及审核原因")
    p_ai_display.add_argument("--job", required=True)
    p_pull = sub.add_parser("pull", help="读回勾选状态")
    p_pull.add_argument("--job", required=True)
    p_pull.add_argument("--wait", type=float, default=0, help="轮询等待分钟数（0=单次）")
    p_pull.add_argument("--poll-interval", type=float, default=30, help="轮询间隔秒")
    p_pull.add_argument("--review-json", default=None, help="本地勾选文件（跳过飞书）")
    p_status = sub.add_parser("status", help="只读汇总")
    p_status.add_argument("--job", required=True)
    p_mirror = sub.add_parser("mirror", help="manifest 状态镜像到「批次进度」表（远程看进度）")
    p_mirror.add_argument("--job", required=True)
    p_mirror.add_argument("--progress", default="", help="进度文本(如 45%%), 转写中定时上报用")
    p_doc = sub.add_parser("doc", help="把选题审阅稿写入飞书文档（阅读台：逐句时间轴 + 重点词高亮）")
    p_doc.add_argument("--job", required=True)
    p_doc.add_argument("--doc-token", default="", help="文档 URL /docx/<token> 段（缺省需 --create）")
    p_doc.add_argument("--create", action="store_true", help="应用自建文档（POST /docx/v1/documents）")
    p_doc.add_argument("--by-account", action="store_true",
                       help="按适用账号分 2 批排版（研究院星座号/商学院商业号），自建新文档")
    p_doc.add_argument("--wipe", action="store_true", help="目标文档非空时也清空重写（危险）")
    p_upload = sub.add_parser("upload-cover", help="上传封面图片到表格")
    p_upload.add_argument("--job", required=True, help="batch-id")
    p_upload.add_argument("--index", type=int, required=True, help="选题序号")
    p_upload.add_argument("--image", required=True, help="封面图片路径")
    args = ap.parse_args()

    if args.cmd == "init":
        return cmd_init(args.base_token)
    if args.cmd == "push":
        return cmd_push(args.job, args.replace)
    if args.cmd == "review-schema":
        return cmd_ai_review_schema(args.apply)
    if args.cmd == "review-exceptions":
        return cmd_review_exceptions(args.job)
    if args.cmd == "pull":
        return cmd_pull(args.job, args.wait, args.poll_interval, args.review_json)
    if args.cmd == "status":
        return cmd_status(args.job)
    if args.cmd == "mirror":
        return cmd_mirror(args.job, args.progress)
    if args.cmd == "doc":
        return cmd_doc(args.job, args.doc_token, wipe=args.wipe, create=args.create,
                       by_account=args.by_account)
    if args.cmd == "upload-cover":
        return cmd_upload_cover(args.job, args.index, args.image)
    return 1


if __name__ == "__main__":
    sys.exit(main())
