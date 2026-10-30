# -*- coding: utf-8 -*-
"""Versioned IP identity and routing profiles.

The batch-level IP is immutable.  Publishing accounts remain clip-level, but
their allowed values and Feishu destination come from the pinned IP profile.
Legacy manifests without an ``ipProfile`` continue to mean Chen Anyi and are
never rewritten merely by being read.
"""
from __future__ import annotations

import copy
import hashlib
import json

from . import config


PROFILE_SCHEMA_VERSION = 1
DEFAULT_IP_ID = "chen-anyi"
GROUP_ROUTE_FILE = "config/ip-routing.json"

_PROFILE_DEFINITIONS = {
    "chen-anyi": {
        "name": "陈安逸老师",
        "aliases": {"chen-anyi", "chen_anyi", "陈安逸", "陈安逸老师"},
        "accountStrategy": "select_one",
        "accounts": ("研究院星座号", "商学院商业号"),
        "fixedTagsByAccount": {
            "研究院星座号": ("陈安逸", "星图深处", "十二星座"),
            "商学院商业号": ("陈安逸", "星图深处", "疗愈商业"),
        },
        "teacherStickerEnabled": True,
        "coverEnabled": True,
        "coverCatalogPath": (
            "素材/陈安逸老师素材/写真素材/封面素材库/catalog.json"
        ),
    },
    "honglian": {
        "name": "红莲老师",
        "aliases": {"honglian", "hong-lian", "红莲", "红莲老师"},
        "accountStrategy": "fixed",
        "accounts": ("塔罗卡牌号",),
        # Fixed publishing tags are intentionally empty until the user defines
        # them.  The title stage will keep the two grounded AI topic tags only.
        "fixedTagsByAccount": {"塔罗卡牌号": ()},
        "teacherStickerEnabled": True,
        "coverEnabled": True,
        "coverCatalogPath": "素材/红莲老师素材/catalog.json",
    },
    "feiyi": {
        "name": "菲一老师",
        "aliases": {"feiyi", "fei-yi", "fei_yi", "菲一", "菲一老师"},
        "accountStrategy": "fixed",
        # 菲一老师固定使用四柱八字号。专属品牌 Tag 尚未定义；贴片和
        # 封面素材已独立入库，仍必须按 IP 隔离使用。
        "accounts": ("四柱八字号",),
        "fixedTagsByAccount": {"四柱八字号": ()},
        "teacherStickerEnabled": True,
        "coverEnabled": True,
        "coverCatalogPath": "素材/菲一老师素材/catalog.json",
    },
}


class IpProfileError(ValueError):
    """The requested IP or pinned routing snapshot is invalid."""


def group_ip_routes() -> dict[str, str]:
    """Load the checked-in Feishu group -> IP routing table."""
    path = (config.ROOT / GROUP_ROUTE_FILE).resolve()
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise IpProfileError(f"IP 群路由配置无法读取：{path}") from error
    if not isinstance(payload, dict) or payload.get("schemaVersion") != 1:
        raise IpProfileError("IP 群路由配置 schemaVersion 必须为 1")
    raw_routes = payload.get("feishuGroups")
    if not isinstance(raw_routes, dict):
        raise IpProfileError("IP 群路由配置缺少 feishuGroups 对象")
    routes = {}
    for chat_id, value in raw_routes.items():
        normalized_chat_id = str(chat_id or "").strip()
        if not normalized_chat_id:
            raise IpProfileError("IP 群路由包含空 chatId")
        raw_ip = value.get("ipId") if isinstance(value, dict) else value
        routes[normalized_chat_id] = normalize_ip_id(raw_ip, default=False)
    return routes


def ip_id_for_chat(chat_id: object) -> str | None:
    value = str(chat_id or "").strip()
    return group_ip_routes().get(value) if value else None


def _selection_table_id(ip_id: str) -> str:
    if ip_id == "chen-anyi":
        return str(config.FEISHU_CHEN_ANYI_TABLE_ID or config.FEISHU_TABLE_ID or "")
    if ip_id == "honglian":
        return str(config.FEISHU_HONGLIAN_TABLE_ID or "")
    if ip_id == "feiyi":
        return str(config.FEISHU_FEIYI_TABLE_ID or "")
    return ""


def normalize_ip_id(value: object, *, default: bool = True) -> str:
    raw = str(value or "").strip()
    if not raw and default:
        return DEFAULT_IP_ID
    lowered = raw.lower()
    for ip_id, definition in _PROFILE_DEFINITIONS.items():
        if raw in definition["aliases"] or lowered in definition["aliases"]:
            return ip_id
    raise IpProfileError(f"未知 IP：{raw or '空'}")


def profile_definition(ip_id: object) -> dict:
    normalized = normalize_ip_id(ip_id)
    return copy.deepcopy(_PROFILE_DEFINITIONS[normalized])


def build_profile_snapshot(ip_id: object) -> dict:
    normalized = normalize_ip_id(ip_id)
    definition = profile_definition(normalized)
    table_id = _selection_table_id(normalized)
    if not table_id:
        raise IpProfileError(f"{definition['name']} 未配置飞书选题子表 tableId")
    snapshot = {
        "schemaVersion": PROFILE_SCHEMA_VERSION,
        "id": normalized,
        "name": definition["name"],
        "accountStrategy": definition["accountStrategy"],
        "accounts": list(definition["accounts"]),
        "fixedTagsByAccount": {
            key: list(value)
            for key, value in definition["fixedTagsByAccount"].items()
        },
        "teacherStickerEnabled": bool(definition["teacherStickerEnabled"]),
        "coverEnabled": bool(definition["coverEnabled"]),
        "coverCatalogPath": str(definition["coverCatalogPath"]),
        "feishuTarget": {
            "baseToken": str(config.FEISHU_BASE_TOKEN or ""),
            "selectionTableId": table_id,
            "batchTableId": str(config.FEISHU_BATCH_TABLE_ID or ""),
        },
    }
    stable = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                        separators=(",", ":")).encode("utf-8")
    snapshot["fingerprint"] = hashlib.sha256(stable).hexdigest()
    return snapshot


def profile_from_manifest(manifest: dict | None) -> dict:
    manifest = manifest or {}
    pinned = manifest.get("ipProfile")
    if isinstance(pinned, dict) and pinned.get("id"):
        profile = copy.deepcopy(pinned)
        normalized = normalize_ip_id(profile.get("id"), default=False)
        if normalized != profile.get("id"):
            raise IpProfileError("manifest.ipProfile.id 不是规范 IP ID")
        expected_name = _PROFILE_DEFINITIONS[normalized]["name"]
        if profile.get("name") != expected_name:
            raise IpProfileError("manifest.ipProfile.name 与 IP ID 不一致")
        return profile
    legacy = build_profile_snapshot(DEFAULT_IP_ID)
    legacy["legacyDefault"] = True
    return legacy


def accounts_for_manifest(manifest: dict | None) -> tuple[str, ...]:
    profile = profile_from_manifest(manifest)
    accounts = tuple(str(item).strip() for item in profile.get("accounts") or []
                     if str(item).strip())
    if not accounts:
        raise IpProfileError("IP 配置没有发布账号")
    return accounts


def fixed_tags_for_manifest(manifest: dict | None) -> dict[str, tuple[str, ...]]:
    profile = profile_from_manifest(manifest)
    raw = profile.get("fixedTagsByAccount") or {}
    return {str(key): tuple(str(tag) for tag in value or [])
            for key, value in raw.items()}


def selection_table_id_for_manifest(manifest: dict | None) -> str:
    profile = profile_from_manifest(manifest)
    target = profile.get("feishuTarget") or {}
    table_id = str(target.get("selectionTableId") or "").strip()
    if not table_id:
        raise IpProfileError(f"{profile.get('name')} 批次没有固定飞书选题子表")
    return table_id


def base_token_for_manifest(manifest: dict | None) -> str:
    profile = profile_from_manifest(manifest)
    target = profile.get("feishuTarget") or {}
    return str(target.get("baseToken") or config.FEISHU_BASE_TOKEN or "").strip()


def profile_for_batch(batch_id: str) -> dict:
    from .core.job import read_manifest
    try:
        manifest = read_manifest(batch_id)
    except Exception:
        # Unit-level validators and old utilities may not own a real job.
        manifest = {}
    return profile_from_manifest(manifest)


def all_ip_names() -> tuple[str, ...]:
    return tuple(value["name"] for value in _PROFILE_DEFINITIONS.values())


def all_accounts() -> tuple[str, ...]:
    result = []
    for value in _PROFILE_DEFINITIONS.values():
        for account in value["accounts"]:
            if account not in result:
                result.append(account)
    return tuple(result)
