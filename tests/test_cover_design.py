import hashlib

import pytest
from PIL import Image

from pipeline import config, cover_design as design, cover_layout_review as review
from pipeline.core.utils import write_json
from pipeline.isolated_agent import fingerprint


def old_cover(folder, account, record):
    master = folder / "master.png"
    folder.mkdir(parents=True)
    Image.new("RGB", (300, 400), "navy").save(master)
    item = {"recordId": record, "account": account, "masterPath": master.name}
    task = {"items": [item]}
    write_json(folder / "cover-production-task.json", task)
    write_json(folder / "cover-production-complete.json", {
        "productionFingerprint": fingerprint(task),
        "items": [{**item, "layout": "清单风",
                   "masterSha256": hashlib.sha256(master.read_bytes()).hexdigest()}]})
    return master


def test_history_filters_other_accounts_records_and_changed_images(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path)
    monkeypatch.setenv("LIVECLIP_COVER_DESIGN_REVIEW", "0")
    current = tmp_path / "here"
    item = {"account": "A", "recordId": "now"}
    assert not design.context(current, item)
    monkeypatch.delenv("LIVECLIP_COVER_DESIGN_REVIEW")
    old_cover(current, "A", "same-batch")
    old_cover(tmp_path / "other", "B", "wrong-account")
    old_cover(tmp_path / "duplicate", "A", "now")
    old_cover(tmp_path / "bad", "A", "changed").write_bytes(b"corrupt")
    old_cover(tmp_path / "prior", "A", "prior")
    ctx = design.context(current, item)
    assert ctx["designReviewVersion"] == 1
    assert [r["path"] for r in ctx["recentCovers"]] == ["prior/master.png"]


def test_history_prefers_only_verified_replacements(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path)
    old_cover(tmp_path / "prior", "A", "r1")
    folder = tmp_path / "prior/cover-revisions/rev1"
    folder.mkdir(parents=True)
    image = folder / "master.png"
    Image.new("RGB", (300, 400), "orange").save(image)
    audit = {"phase": "uploaded", "originalBatch": "prior", "recordId": "r1",
             "masterSha256": hashlib.sha256(image.read_bytes()).hexdigest()}
    write_json(folder / "replacement.json", audit)
    assert design.history(tmp_path / "here", "A", "r2")[0]["path"] == "prior/master.png"
    write_json(folder / "replacement.json", {**audit, "phase": "verified"})
    row, = design.history(tmp_path / "here", "A", "r2")
    assert row["path"] == "prior/cover-revisions/rev1/master.png"


def test_design_audit_uses_thumbnails_but_does_not_change_generation_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path)
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    monkeypatch.setenv("LIVECLIP_COVER_DESIGN_REVIEW", "1")
    past = old_cover(tmp_path / "old", "A", "old")
    current = tmp_path / "current"
    image = old_cover(current, "A", "new")
    base = {"index": 1, "recordId": "new", "account": "A",
            "layoutSpec": {"name": "四角大字", "geometry": "两行大字", "cardCount": [0, 0],
                           "titleArea": "four-corners"},
            "mainTitle": "情绪价值", "subtitle": "体验", "informationCards": []}
    item = {**base, **design.context(current, base)}
    prompt = review.compose_prompt(base, "情绪价值，体验。" * 20)
    assert review.compose_prompt(item, prompt) == prompt
    monkeypatch.setenv("LIVECLIP_COVER_DESIGN_REVIEW", "0")
    evidence = dict(finish="字形有变化", detail="手机辨识清楚", coherence="与主题呼应", variation="不同于旧图")
    calls = []
    def worker(directory, task_id, instructions, material, **options):
        calls.append((instructions, material))
        result = {"passed": True, "reason": "通过"}
        if "reviewImages" in material:
            result["designEvidence"] = evidence.copy()
            options["validate_result"](result)
        receipt = {"sessionId": task_id, "reviewSubject": material["reviewSubject"],
                   "executionPolicy": "fresh-hermes-no-tools-v1",
                   "inputFingerprint": fingerprint({"instructions": instructions, "material": material}),
                   "result": result}
        write_json(directory / "isolated-tasks" / (task_id + ".json"), receipt)
        return receipt
    monkeypatch.setattr(review, "run_task", worker)
    plan = review.review_prompt(current, item, prompt)
    assert design.PLAN in calls[-1][0] and "reviewImages" not in calls[-1][1]
    receipt = review.review_image(current, item, image, "hash", [], plan)
    assert design.VISUAL in calls[-1][0]
    assert len(calls[-1][1]["reviewImages"]) == 3
    review.verify_receipt(current, receipt, "visual", 1, "hash")
    receipt["designEvidence"]["finish"] = "篡改"
    with pytest.raises(review.CoverLayoutError, match="收据"):
        review.verify_receipt(current, receipt, "visual", 1, "hash")
    past.write_bytes(b"changed")
    review.review_image(current, item, image, "hash", [], plan)
    assert len(calls[-1][1]["reviewImages"]) == 2
    del evidence["variation"]
    with pytest.raises(ValueError, match="差异性"):
        review.review_image(current, item, image, "hash", [], plan)
