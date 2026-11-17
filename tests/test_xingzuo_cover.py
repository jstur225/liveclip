import hashlib
import json
import time
from pathlib import Path

import pytest
from PIL import Image

import pipeline.config as config
import pipeline.core.job as job_state
import pipeline.xingzuo_cover as cover
from pipeline.correction_lexicon import build_snapshot
from pipeline.core.utils import read_json, write_json


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fake_skill(tmp_path: Path) -> Path:
    skill = tmp_path / "skill"
    files = {
        "SKILL.md": "---\nname: xingzuo-cover\n---\n# rules\n",
        "references/style-templates.md": "# layouts\n",
        "references/liveclip-contract.md": "# contract\n",
        "references/iphone-source-profile.json": "{}\n",
        "scripts/export_provenance_jpeg.py": "# exporter\n",
        "scripts/import_reference_assets.py": "# importer\n",
        "scripts/liveclip_cover_runtime.py": "# runtime\n",
    }
    for relative, text in files.items():
        path = skill / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return skill


def _fake_catalog(root: Path) -> tuple[Path, str]:
    catalog_dir = (root / "素材" / "陈安逸老师素材" / "写真素材"
                   / "封面素材库")
    master = catalog_dir / "masters" / "TEACHER-01.jpg"
    master.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (300, 400), "purple").save(master, format="JPEG")
    source_hash = _sha256(master)
    write_json(catalog_dir / "catalog.json", {
        "schemaVersion": 1,
        "assets": [{
            "assetId": "TEACHER-01",
            "status": "approved",
            "generationMode": "reference_image_edit",
            "masterPath": "masters/TEACHER-01.jpg",
            "sourceSha256": source_hash,
            "moods": ["通用"],
            "recommendedUses": ["默认封面"],
            "accountFit": ["研究院星座号", "商学院商业号"],
            "qa": {
                "referenceReview": "approved",
                "identityReferenceReadable": True,
            },
        }],
    })
    return master, source_hash


def _rendered_job(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    monkeypatch.setattr(job_state, "JOBS_DIR", jobs)
    monkeypatch.setattr(job_state, "SOURCE_MANIFEST", tmp_path / "source-manifest.json")
    manifest = job_state.create_job(str(source))
    batch_id = manifest["batchId"]
    job_state.update_manifest(
        batch_id,
        stage="rendered",
        cover_pipeline=cover.POLICY,
        orchestration={"state": "rendering", "selectedIndexes": [1]},
    )
    directory = job_state.job_dir(batch_id)
    write_json(directory / "subtitle-approved-plan.json", [{
        "index": 1,
        "recordId": "rec-1",
        "title": "D1｜水瓶座10月：格局觉醒，认知破局",
        "account": ["研究院星座号"],
        "coreViewpoint": "格局觉醒带来认知破局",
        "approvedSubtitles": [{"text": "先理解格局，再完成认知破局"}],
    }])
    return batch_id, directory


def test_layout_rotation_is_cross_batch_idempotent_and_skips_monthly_split(
        tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    monkeypatch.setattr(config, "XINGZUO_COVER_STATE_DIR", state_dir)
    state_dir.mkdir()
    write_json(state_dir / "layout-rotation.json", {
        "schemaVersion": 1, "nextSequence": 1, "reservations": {},
    })
    items = [{
        "index": 1, "recordId": "rec-month", "title": "水瓶座10月运势",
    }]

    first = cover.reserve_layouts("batch-a", items)[1]
    second = cover.reserve_layouts("batch-a", items)[1]

    assert first == second
    assert first["layout"] == "科普问答"
    assert first["skipped"] == [{
        "sequence": 1,
        "layout": "巨字拆分",
        "reason": "星座月运标题禁止巨字拆分",
    }]
    ledger = read_json(state_dir / "layout-rotation.json")
    assert ledger["nextSequence"] == 3
    assert len(ledger["reservations"]) == 1


def test_layout_rotation_includes_four_corners_and_preserves_existing_reservations(
        tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setattr(config, "XINGZUO_COVER_STATE_DIR", state_dir)
    boundary = cover.LAYOUTS.index("镜像对字") + 1
    existing = {
        "key": "batch-old:rec-old", "sequence": boundary - 1,
        "layout": "镜像对字", "skipped": [], "reservedAt": "before-upgrade",
    }
    write_json(state_dir / "layout-rotation.json", {
        "schemaVersion": 1, "nextSequence": boundary,
        "reservations": {existing["key"]: existing},
    })
    old_items = [{"index": 1, "recordId": "rec-old", "title": "格局觉醒"}]
    new_items = [{"index": 1, "recordId": "rec-new", "title": "格局觉醒"}]

    assert cover.reserve_layouts("batch-old", old_items)[1] == existing
    first = cover.reserve_layouts("batch-new", new_items)[1]
    ledger = read_json(state_dir / "layout-rotation.json")
    assert first["layout"] == "四角大字"
    assert cover.reserve_layouts("batch-new", new_items)[1] == first
    assert read_json(state_dir / "layout-rotation.json") == ledger
    following = cover.reserve_layouts("batch-next", [{
        "index": 1, "recordId": "rec-next", "title": "格局觉醒",
    }])[1]
    assert following["layout"] == "大字压顶"
    assert following["sequence"] == first["sequence"] + 1
    assert read_json(state_dir / "layout-rotation.json")["reservations"][existing["key"]] == existing


def test_layout_rotation_refuses_a_live_concurrent_lock(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setattr(config, "XINGZUO_COVER_STATE_DIR", state_dir)
    write_json(state_dir / ".layout-rotation.lock", {
        "pid": 123,
        "host": "other-runner",
        "epoch": time.time(),
    })

    with pytest.raises(cover.XingzuoCoverError, match="另一执行者"):
        cover.reserve_layouts("batch-lock", [{
            "index": 1, "recordId": "rec-lock", "title": "测试主题",
        }])


@pytest.mark.parametrize("layout,scoped", [("大字压顶", False), ("四角大字", False), ("大字压顶", True)])
def test_planning_apply_and_technical_finalize_contract(tmp_path, monkeypatch, layout, scoped):
    batch_id, directory = _rendered_job(tmp_path, monkeypatch)
    if scoped:
        manifest = job_state.read_manifest(batch_id)
        orchestration = manifest["orchestration"]
        orchestration["retest"] = {"active": True, "coverRecordIds": ["rec-1"]}
        job_state.update_manifest(batch_id, orchestration=orchestration)
        approved_path = directory / "subtitle-approved-plan.json"
        approved = read_json(approved_path)
        approved.append({**approved[0], "index": 2, "recordId": "rec-to-skip"})
        write_json(approved_path, approved)
    skill = _fake_skill(tmp_path)
    source_photo, source_hash = _fake_catalog(tmp_path / "project")
    monkeypatch.setattr(config, "ROOT", tmp_path / "project")
    monkeypatch.setattr(config, "XINGZUO_COVER_SKILL_DIR", skill)
    monkeypatch.setattr(config, "XINGZUO_COVER_STATE_DIR", tmp_path / "state")
    lexicon = build_snapshot(
        [("lex-1", "玄学", "Xuan学", "发布文案")], fetched_at="test")
    monkeypatch.setattr(cover, "load_publish_lexicon", lambda: lexicon)
    monkeypatch.setattr(cover, "record_job_policy_report",
                        lambda *_args, **_kwargs: {})

    if layout == "四角大字":
        state_dir = config.XINGZUO_COVER_STATE_DIR
        state_dir.mkdir()
        write_json(state_dir / "layout-rotation.json", {
            "schemaVersion": 1,
            "nextSequence": cover.LAYOUTS.index("镜像对字") + 1,
            "reservations": {},
        })
    task = cover.prepare_task(batch_id)
    assert task["provider"] == "xingzuo-cover"
    assert [item["recordId"] for item in task["items"]] == ["rec-1"]
    assert task["items"][0]["layoutReservation"]["layout"] == layout
    assert task["catalog"]["assetIds"] == ["TEACHER-01"]
    assert task["catalog"]["assets"][0]["moods"] == ["通用"]
    assert task["catalog"]["assets"][0]["accountFit"] == ["研究院星座号", "商学院商业号"]

    proposal_path = directory / cover.PLANNING_PROPOSALS_JSON
    proposals = read_json(proposal_path)
    proposals["items"][0].update({
        "mainTitle": "格局觉醒" if layout == "四角大字" else "水瓶座10月",
        "mainTitleSourceQuote": "格局觉醒" if layout == "四角大字" else "水瓶座10月",
        "subtitle": "格局觉醒",
        "subtitleSourceQuote": "格局觉醒",
        "informationCards": [] if layout == "四角大字" else [{
            "text": "认知破局", "sourceQuote": "认知破局",
        }],
        "scene": "亮紫疗愈星空",
        "visualMetaphor": "人物身后的半透明星图轮盘",
        "photoAssetId": "TEACHER-01",
        "prompt": (
            "参考人物照片保持身份一致。3:4竖版封面，亮紫疗愈星空背景。"
            "主标题逐字写水瓶座10月，副标题逐字写格局觉醒，信息卡逐字写认知破局。"
            "人物胸部以上，占画面55%，使用宋体和强明度对比。"
            "人物身后放半透明星图轮盘，检查五官手部和所有文字，不要水印和额外人物。"
        ),
        "reason": "标题、账号和月运内容与大字压顶版式匹配",
    })
    write_json(proposal_path, proposals)

    dry_run = cover.apply_proposals(batch_id, dry_run=True)
    applied = cover.apply_proposals(batch_id)
    assert dry_run["items"] == applied["items"] == 1
    production = read_json(directory / cover.PRODUCTION_TASK_JSON)
    state = read_json(directory / cover.PRODUCTION_STATE_JSON)
    state["resumeSentinel"] = "must-survive-repeated-apply"
    write_json(directory / cover.PRODUCTION_STATE_JSON, state)
    reapplied = cover.apply_proposals(batch_id)
    state = read_json(directory / cover.PRODUCTION_STATE_JSON)
    assert reapplied["reused"] is True
    assert state["resumeSentinel"] == "must-survive-repeated-apply"
    item = production["items"][0]
    assert item["layout"] == layout
    assert item["informationCards"] == proposals["items"][0]["informationCards"]
    progress = state["items"][0]
    assert Path(item["sourcePhoto"]) == source_photo
    assert item["sourcePhotoSha256"] == source_hash

    master = directory / item["masterPath"]
    upload = directory / item["uploadPath"]
    provenance = directory / item["provenancePath"]
    qa_path = directory / item["visualQaPath"]
    master.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (300, 400), "navy").save(master, format="PNG")
    Image.new("RGB", (300, 400), "navy").save(upload, format="JPEG")
    write_json(provenance, {
        "record_id": "rec-1",
        "output_sha256": _sha256(upload),
        "source_capture": {
            "source_file_sha256": source_hash,
            "source_asset_id": "TEACHER-01",
        },
    })
    write_json(qa_path, {
        "recordId": "rec-1",
        "decision": "accepted_after_max_attempts",
        "masterSha256": _sha256(master),
        "warnings": ["第三次仍有轻微手部告警"],
        "reviewerRole": "pipeline-ai",
    })
    progress.update({
        "status": "completed",
        "finalDecision": "accepted_after_max_attempts",
        "attempts": [
            {"attempt": 1, "status": "visual_rejected",
             "promptSha256": "prompt-1", "outputSha256": "old-1",
             "visualQa": {"decision": "retry", "reason": "第一次错字"}},
            {"attempt": 2, "status": "visual_rejected",
             "promptSha256": "prompt-2", "outputSha256": "old-2",
             "visualQa": {"decision": "retry", "reason": "第二次手部异常"}},
            {"attempt": 3, "status": "accepted",
             "promptSha256": "prompt-3", "outputSha256": _sha256(master),
             "visualQa": {"decision": "accepted_after_max_attempts",
                          "reason": "第三次仅有轻微视觉问题"}},
        ],
    })
    write_json(directory / cover.PRODUCTION_STATE_JSON, state)

    report = cover.finalize(batch_id)
    repeated = cover.finalize(batch_id)

    assert report["items"] == repeated["items"]
    assert report["items"][0]["uploadPath"] == item["uploadPath"]
    assert report["items"][0]["visualQaDecision"] == "accepted_after_max_attempts"
    manifest = job_state.read_manifest(batch_id)
    assert manifest["stage"] == "cover_generated"
    assert manifest["artifacts"]["coverVisualWarnings"] == 1
