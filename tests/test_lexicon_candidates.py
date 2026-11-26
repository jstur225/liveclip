import json

from pipeline.correction_lexicon import build_snapshot
from pipeline.lexicon_candidates import route_candidates


def candidate(suggestion="扩香石"):
    return {"term": "阔香石", "suggestion": suggestion, "kind": "product", "utteranceIndex": 0}


def route(tmp_path, batch, source, submitted, text="我们还有阔香石、小宋播百玄关和13号商品。"):
    directory = tmp_path / batch
    directory.mkdir(exist_ok=True)
    rows = [{"text": text, "start_time": 1000}]
    snapshot = build_snapshot([("rec1", "小宋播", "小颂钵", "")])
    manifest = {"orchestration": {"sourceFingerprint": {"sha256": source}}}
    return route_candidates(submitted, rows, snapshot, manifest, directory)


def test_only_matching_short_candidates_from_independent_materials_enter_queue(tmp_path):
    mixed = [
        candidate(),
        "小宋播百玄关",
        {"term": "13号", "suggestion": "14号", "kind": "term", "utteranceIndex": 0},
    ]
    entries, terms = route(tmp_path, "b1", "same-source", mixed)
    assert terms["new"] == []
    assert entries[0]["reason"] == "awaiting_independent_source"
    assert entries[1]["existingMatches"] == [{"term": "小宋播", "correction": "小颂钵"}]
    assert entries[1]["remainingText"] == "百玄关"
    assert entries[2]["reason"] == "batch_only"
    for name in ("correction-report.json", "correction-audit-report.json"):
        (tmp_path / "b1" / name).write_text(
            json.dumps({"lexiconCandidates": entries}), encoding="utf-8")

    same, terms = route(tmp_path, "rerun", "same-source", [candidate()])
    assert same[0]["reason"] == "awaiting_independent_source"
    assert terms["new"] == []
    overlap, terms = route(tmp_path, "clip", "clipped-source", [candidate()])
    assert overlap[0]["reason"] == "overlapping_source_excerpt"
    assert terms["new"] == []
    independent_text = "这个阔香石会搭配我们这次的小礼盒一起寄出。"
    other, terms = route(
        tmp_path, "b2", "different-source", [candidate(), candidate()], independent_text)
    assert len(other) == 1
    assert other[0]["evidenceBatches"] == ["b1", "b2"]
    assert terms["new"] == ["阔香石"]
    conflict, terms = route(
        tmp_path, "b2", "different-source", [candidate(), candidate("矿香石")], independent_text)
    assert all(item["reason"] == "conflicting_suggestions" for item in conflict)
    assert terms["new"] == []
