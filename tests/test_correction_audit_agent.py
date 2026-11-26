import json

import pytest

import pipeline.correction_audit_agent as audit_module
from pipeline.correction_lexicon import build_snapshot


def utterance(text, start=1000, end=5000):
    return {
        "start_time": start,
        "end_time": end,
        "text": text,
        "words": [
            {"text": char, "start_time": start, "end_time": end}
            for char in text
        ],
    }


def proposal(index, before, after):
    return {
        "utteranceIndex": index,
        "originalText": before,
        "correctedText": after,
        "category": "识别错误",
        "reason": "结合星座语境可确定为同音识别错误",
        "confidence": "high",
    }


def test_post_lexicon_audit_requires_all_windows_and_protects_terms(tmp_path, monkeypatch):
    directory = tmp_path / "b1"
    directory.mkdir()
    rows = [
        utterance("大白羊们，9月份运势来了。", 0, 3000),
        utterance("非常适合谈下那些久攻不下的合作。", 3000, 7000),
    ]
    source = {"result": {"utterances": rows}}
    (directory / "semantic-source.json").write_text(
        json.dumps(source, ensure_ascii=False), encoding="utf-8")
    semantic_rows = [
        utterance("大白杨们，9月份运势来了。", 0, 3000),
        utterance("非常适合谈下那些九攻不下的合作。", 3000, 7000),
    ]
    (directory / "semantic-source.semantic-corrected.json").write_text(
        json.dumps({"result": {"utterances": semantic_rows}}, ensure_ascii=False),
        encoding="utf-8")
    (directory / "transcript.json").write_text("[]", encoding="utf-8")
    snapshot = build_snapshot([
        ("r1", "大白杨们", "大白羊们", "白羊座段落开头"),
        ("r2", "九攻不下", "久攻不下", "合作语境"),
    ])

    class FakeClient:
        def fetch(self):
            return self.snapshot

        def add_unknown_terms(self, terms, **_):
            pytest.fail("单批疑点不应写入飞书")

    client = FakeClient()
    client.snapshot = snapshot

    monkeypatch.setattr(
        audit_module, "read_manifest",
        lambda *_: {"stage": "corrected", "sourcePath": "test.mp4"})
    monkeypatch.setattr(audit_module, "job_dir", lambda *_: directory)
    monkeypatch.setattr(audit_module, "update_manifest", lambda *_, **__: None)
    monkeypatch.setattr(
        audit_module, "analyze_asr_surface",
        lambda *_: {"readyForTopicSelection": True})

    task = audit_module.prepare_task(
        "b1", window_size=1, lexicon_client=client)
    client.snapshot = build_snapshot([
        (row.record_id, row.recognized, row.corrected, row.context)
        for row in snapshot.entries
    ] + [("r3", "9月份", "", "新待确认上下文")])
    assert client.snapshot.fingerprint != snapshot.fingerprint
    assert client.snapshot.rules_fingerprint == snapshot.rules_fingerprint
    payload_path = directory / audit_module.PROPOSALS_JSON
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    assert len(task["windows"]) == 2
    assert all(
        item["lexicalReviewComplete"] is False
        for item in payload["reviewedWindows"])
    assert "词表精确替换已经独立完成" in (
        directory / audit_module.TASK_MD).read_text(encoding="utf-8")

    payload["reviewedWindows"][0]["lexicalReviewComplete"] = True
    payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SystemExit, match="尚未完成字词语义复核"):
        audit_module.apply_proposals(
            "b1", dry_run=True, lexicon_client=client)

    payload["reviewedWindows"][1]["lexicalReviewComplete"] = True
    payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    preview = audit_module.apply_proposals(
        "b1", dry_run=True, lexicon_client=client)
    assert preview["appliedCount"] == 0

    payload["proposals"] = [
        proposal(0, rows[0]["text"], "大白杨们，9月份运势来了。"),
    ]
    payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SystemExit, match="词表源词或目标词"):
        audit_module.apply_proposals(
            "b1", dry_run=True, lexicon_client=client)

    payload["proposals"] = [proposal(0, rows[0]["text"], "大白羊们，9月份的运势来了。")]
    payload["unknownTerms"] = [rows[0]["text"], "这段转录里没有的句子", {"kind": []}]
    payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    write_json = audit_module.write_json

    def interrupted(path, value):
        if path.name == "transcript.json":
            raise OSError("interrupted local write")
        write_json(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(audit_module, "write_json", interrupted)
        with pytest.raises(OSError, match="interrupted local write"):
            audit_module.apply_proposals("b1", lexicon_client=client)

    assert (directory / audit_module.APPLY_CHECKPOINT).exists()
    assert not (directory / audit_module.REPORT_JSON).exists()
    report = audit_module.apply_proposals("b1", lexicon_client=client)
    assert report["appliedCount"] == 1
    assert [item["reason"] for item in report["lexiconCandidates"]] == [
        "batch_only", "invalid_source_span", "invalid_source_span",
    ]
    assert "9月份的运势" in (directory / "transcript.json").read_text(encoding="utf-8")
    assert not (directory / audit_module.APPLY_CHECKPOINT).exists()
