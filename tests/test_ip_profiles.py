import json

import pytest

import pipeline.config as config
import pipeline.core.job as job_state
import pipeline.feishu_sync as feishu
import pipeline.workflow as workflow
import pipeline.xingzuo_cover as cover
from pipeline.ip_profiles import (build_profile_snapshot, ip_id_for_chat,
                                  profile_from_manifest,
                                  selection_table_id_for_manifest)
from pipeline.topic_agent import (TopicProposalError, source_fingerprint,
                                  validate_topic_payload)


@pytest.fixture
def routed_jobs(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    source_manifest = tmp_path / "workspace" / "raw" / "source-manifest.json"
    monkeypatch.setattr(job_state, "JOBS_DIR", jobs)
    monkeypatch.setattr(job_state, "SOURCE_MANIFEST", source_manifest)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: False)
    monkeypatch.setattr(config, "FEISHU_BASE_TOKEN", "base-token")
    monkeypatch.setattr(config, "FEISHU_TABLE_ID", "tbl-chen")
    monkeypatch.setattr(config, "FEISHU_CHEN_ANYI_TABLE_ID", "tbl-chen")
    monkeypatch.setattr(config, "FEISHU_HONGLIAN_TABLE_ID", "tbl-honglian")
    monkeypatch.setattr(config, "FEISHU_FEIYI_TABLE_ID", "tbl-feiyi")
    monkeypatch.setattr(config, "FEISHU_BATCH_TABLE_ID", "tbl-batches")
    return jobs


def test_honglian_ingest_pins_ip_table_and_visual_assets(routed_jobs):
    source = routed_jobs.parent / "honglian.mp4"
    source.write_bytes(b"honglian-material")

    result = workflow.ingest(
        str(source),
        json.dumps({"materialType": "口播素材"}, ensure_ascii=False),
        "红莲老师",
    )

    manifest = job_state.read_manifest(result["batchId"])
    profile = manifest["ipProfile"]
    assert profile["id"] == "honglian"
    assert profile["name"] == "红莲老师"
    assert profile["accounts"] == ["塔罗卡牌号"]
    assert profile["accountStrategy"] == "fixed"
    assert profile["feishuTarget"]["selectionTableId"] == "tbl-honglian"
    assert profile["teacherStickerEnabled"] is True
    assert profile["coverCatalogPath"] == "素材/红莲老师素材/catalog.json"
    assert manifest["coverPipeline"]["enabled"] is True
    assert workflow._feishu_url(result["batchId"]) == (
        "https://feishu.cn/base/base-token?table=tbl-honglian")

    catalog_path = cover._catalog_path(manifest)
    _, catalog, assets = cover._catalog(catalog_path)
    assert catalog["policy"]["ipId"] == "honglian"
    assert set(assets) == {
        "HONGLIAN-FULL-01",
        "HONGLIAN-CLOSE-01",
        "HONGLIAN-BOHO-CORSET-01",
        "HONGLIAN-PURPLE-PLAID-01",
        "HONGLIAN-NAVY-THEMED-01",
        "HONGLIAN-OLIVE-SUNMOON-01",
        "HONGLIAN-BROWN-SHAWL-01",
        "HONGLIAN-BURGUNDY-CELESTIAL-01",
        "HONGLIAN-RED-SHAWL-01",
        "HONGLIAN-TEAL-WINE-SUIT-01",
    }


def test_feishu_group_route_pins_chen_anyi_and_rejects_conflict(routed_jobs):
    source = routed_jobs.parent / "group-route.mp4"
    source.write_bytes(b"group-route")
    origin = json.dumps({
        "chatId": "oc_454df2528b272c9e8b5315c726b39306",
        "materialType": "口播素材",
    }, ensure_ascii=False)

    result = workflow.ingest(str(source), origin)
    manifest = job_state.read_manifest(result["batchId"])
    assert manifest["ipProfile"]["id"] == "chen-anyi"
    assert manifest["orchestration"]["origin"]["ipTeacher"] == "陈安逸老师"

    with pytest.raises(workflow.WorkflowError, match="已固定为 陈安逸老师"):
        workflow.ingest(str(source), origin, "红莲老师")


def test_honglian_group_route_is_registered():
    assert ip_id_for_chat(
        "oc_312d5ee8680f8f3072fd1ac0421fdfd5") == "honglian"


def test_feiyi_ingest_is_group_routed_and_visuals_are_ip_isolated(routed_jobs):
    source = routed_jobs.parent / "feiyi.mp4"
    source.write_bytes(b"feiyi-material")
    origin = json.dumps({
        "chatId": "oc_ebbbd6fc3fb51de05e783569cdfbe76a",
        "materialType": "口播素材",
    }, ensure_ascii=False)

    result = workflow.ingest(str(source), origin)
    manifest = job_state.read_manifest(result["batchId"])
    profile = manifest["ipProfile"]

    assert profile["id"] == "feiyi"
    assert profile["name"] == "菲一老师"
    assert profile["accounts"] == ["四柱八字号"]
    assert profile["accountStrategy"] == "fixed"
    assert profile["fixedTagsByAccount"] == {"四柱八字号": []}
    assert profile["feishuTarget"]["selectionTableId"] == "tbl-feiyi"
    assert profile["teacherStickerEnabled"] is True
    assert profile["coverEnabled"] is True
    assert profile["coverCatalogPath"] == "素材/菲一老师素材/catalog.json"
    assert manifest["coverPipeline"]["enabled"] is True
    assert manifest["orchestration"]["origin"]["ipTeacher"] == "菲一老师"
    assert workflow._feishu_url(result["batchId"]) == (
        "https://feishu.cn/base/base-token?table=tbl-feiyi")

    catalog_path = cover._catalog_path(manifest)
    _, catalog, assets = cover._catalog(catalog_path)
    assert catalog["policy"]["ipId"] == "feiyi"
    assert set(assets) == {
        "FEIYI-FRONT-HANDS-01",
        "FEIYI-ANGLE-SMILE-01",
        "FEIYI-ANGLE-CALM-01",
        "FEIYI-FRONT-STANDING-01",
        "FEIYI-ANGLE-GESTURE-01",
        "FEIYI-GOLD-JINRONG-01",
        "FEIYI-PAISLEY-CARDIGAN-01",
        "FEIYI-YELLOW-VEST-01",
        "FEIYI-BROWN-FLORAL-DRESS-01",
        "FEIYI-GREEN-VEST-JEANS-01",
        "FEIYI-PINK-CHIFFON-01",
        "FEIYI-CAPE-COAT-01",
        "FEIYI-BLACK-GOLD-EMBROIDERY-01",
        "FEIYI-MIST-BLUE-KIMONO-01",
    }


def test_feiyi_fixed_account_and_feishu_record_fields(routed_jobs):
    profile = build_profile_snapshot("feiyi")
    rows = _utterances()
    fingerprint = source_fingerprint(rows)
    payload = {
        "batchId": "b-feiyi", "sourceFingerprint": fingerprint,
        "targetCount": 1, "proposals": [_proposal([])],
    }
    checked = validate_topic_payload(
        payload, rows, batch_id="b-feiyi", fingerprint=fingerprint,
        target_count=1, profile=profile)
    assert checked[0]["account"] == ["四柱八字号"]

    source = routed_jobs.parent / "feiyi-row.mp4"
    source.write_bytes(b"feiyi-row")
    manifest = job_state.create_job(str(source), ip_profile=profile)
    fields = feishu._record_fields({
        "batchId": manifest["batchId"], "index": 1,
        "account": ["商学院商业号"],
    }, manifest["batchId"])
    assert fields["IP老师"] == "菲一老师"
    assert fields["适用账号"] == ["四柱八字号"]


def test_legacy_manifest_stays_on_chen_anyi_profile(routed_jobs):
    source = routed_jobs.parent / "legacy.mp4"
    source.write_bytes(b"legacy")
    manifest = job_state.create_job(str(source))

    profile = profile_from_manifest(manifest)
    assert profile["id"] == "chen-anyi"
    assert profile["legacyDefault"] is True
    assert profile["coverCatalogPath"] == (
        "素材/陈安逸老师素材/写真素材/封面素材库/catalog.json")
    assert selection_table_id_for_manifest(manifest) == "tbl-chen"


def test_old_chen_catalog_snapshot_routes_to_unified_directory(routed_jobs):
    profile = build_profile_snapshot("chen-anyi")
    profile["coverCatalogPath"] = (
        "素材/老师写真照片封面素材/封面素材库/catalog.json")
    path = cover._catalog_path({"ipProfile": profile})
    assert path == (
        config.ROOT / "素材" / "陈安逸老师素材" / "写真素材"
        / "封面素材库" / "catalog.json").resolve()


def _utterances():
    return [{
        "start_time": index * 15000,
        "end_time": index * 15000 + 4000,
        "text": f"第{index + 1}句讲解塔罗卡牌与关系选择",
    } for index in range(4)]


def _proposal(account):
    return {
        "topicIndex": 1,
        "startUtteranceIndex": 0,
        "endUtteranceIndex": 3,
        "coreViewpoint": "塔罗卡牌可以帮助理解关系中的真实选择",
        "account": account,
        "aiTags": ["关系选择", "塔罗解读"],
        "keywords": ["塔罗卡牌", "关系选择"],
        "openingReason": "开头直接进入塔罗卡牌主题",
        "closingReason": "结尾完成关系选择的解释",
        "completenessReason": "包含问题、分析过程和完整结论",
        "selectionReason": "主题完整且适合塔罗卡牌账号发布",
        "hook": {"startUtteranceIndex": 1, "endUtteranceIndex": 1,
                 "reason": "中段出现明确关系判断"},
    }


def test_honglian_topic_account_is_fixed_and_wrong_account_is_rejected(
        routed_jobs):
    profile = build_profile_snapshot("honglian")
    rows = _utterances()
    fingerprint = source_fingerprint(rows)

    payload = {
        "batchId": "b1", "sourceFingerprint": fingerprint,
        "targetCount": 1, "proposals": [_proposal([])],
    }
    checked = validate_topic_payload(
        payload, rows, batch_id="b1", fingerprint=fingerprint,
        target_count=1, profile=profile)
    assert checked[0]["account"] == ["塔罗卡牌号"]

    payload["proposals"] = [_proposal(["商学院商业号"])]
    with pytest.raises(TopicProposalError, match="固定为：塔罗卡牌号"):
        validate_topic_payload(
            payload, rows, batch_id="b1", fingerprint=fingerprint,
            target_count=1, profile=profile)


def test_feishu_record_fields_write_ip_and_fixed_account(routed_jobs):
    source = routed_jobs.parent / "rows.mp4"
    source.write_bytes(b"rows")
    manifest = job_state.create_job(
        str(source), ip_profile=build_profile_snapshot("honglian"))
    fields = feishu._record_fields({
        "batchId": manifest["batchId"], "index": 1,
        "account": ["商学院商业号"],
    }, manifest["batchId"])
    assert fields["IP老师"] == "红莲老师"
    assert fields["适用账号"] == ["塔罗卡牌号"]
