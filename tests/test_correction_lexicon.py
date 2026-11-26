import json
from uuid import UUID

import pytest

from pipeline.correction_lexicon import (
    CorrectionLexiconClient,
    LexiconError,
    PendingTermWrite,
    build_snapshot,
)


def test_snapshot_separates_known_pending_and_ignores_blank_rows():
    snapshot = build_snapshot([
        ("r1", None, None, None),
        ("r2", "小额通", "小鹅通", "原句：像小额通一样"),
        ("r3", "青天间", "", "原句：这里是青天间"),
        ("r4", "小额通", None, None),
    ], revision=7, fetched_at="2026-08-24 15:00:00")

    assert snapshot.known == {"小额通": "小鹅通"}
    assert snapshot.pending == {"青天间"}
    assert snapshot.pending_contexts == {"青天间": "原句：这里是青天间"}
    assert snapshot.ignored_blank_rows == 1
    assert snapshot.public_dict()["snapshotOnly"] is True
    assert snapshot.public_dict()["pendingEntries"] == [
        {"recognizedTerm": "青天间", "context": "原句：这里是青天间"}
    ]


def test_snapshot_rejects_conflicting_human_corrections():
    with pytest.raises(LexiconError, match="存在冲突"):
        build_snapshot([
            ("r1", "小额通", "小鹅通"),
            ("r2", "小额通", "小额童"),
        ])


def test_snapshot_allows_exact_approved_brand_spelling_only():
    snapshot = build_snapshot([
        ("r1", "心矿", "心礦", "原句：我们心矿上"),
    ])
    assert snapshot.known == {"心矿": "心礦"}

    with pytest.raises(LexiconError, match="必须为简体"):
        build_snapshot([("r2", "品牌", "傳統品牌")])


def test_add_unknown_terms_writes_context_and_never_updates_existing_rows():
    calls = []

    def runner(args):
        calls.append(args)
        return {"ok": True, "data": {"record": {"record_id": "new"}}}

    client = CorrectionLexiconClient(
        base_token="base", table_id="table", runner=runner)
    snapshot = build_snapshot([
        ("r1", "小额通", "小鹅通"),
        ("r2", "青天间", ""),
    ])

    result = client.add_unknown_terms(
        ["小额通", "青天间", "胖若来", "胖若来"],
        contexts={"胖若来": "前文：企业家\n原句：胖若来的老板\n后文：榜样"},
        snapshot=snapshot)

    assert result == {
        "added": ["胖若来"],
        "skippedExisting": ["小额通", "青天间"],
    }
    assert len(calls) == 1
    assert calls[0][calls[0].index("--as") + 1] == "bot"
    payload = json.loads(calls[0][calls[0].index("--json") + 1])
    assert payload == {
        "识别词": "胖若来",
        "上下文": "前文：企业家\n原句：胖若来的老板\n后文：榜样",
    }
    assert "--record-id" not in calls[0]


def test_add_unknown_term_without_context_is_rejected():
    client = CorrectionLexiconClient(
        base_token="base", table_id="table", runner=lambda _: {})
    with pytest.raises(LexiconError, match="缺少上下文"):
        client.add_unknown_terms(
            ["胖若来"], contexts={}, snapshot=build_snapshot([]))


def test_fetch_reads_three_fields_and_allows_empty_rows():
    def runner(args):
        assert "+record-list" in args
        assert args[args.index("--as") + 1] == "bot"
        return {
            "ok": True,
            "data": {
                "data": [
                    ["胖若来", "胖东来", "原句：胖若来的老板"],
                    [None, None, None],
                ],
                "fields": ["识别词", "纠正词", "上下文"],
                "record_id_list": ["r1", "r2"],
                "has_more": False,
                "rev": 9,
            },
        }

    client = CorrectionLexiconClient(
        base_token="base", table_id="table", runner=runner)
    snapshot = client.fetch()

    assert snapshot.known == {"胖若来": "胖东来"}
    assert snapshot.revision == 9
    assert snapshot.ignored_blank_rows == 1


def test_openapi_fallback_reads_and_creates_records(monkeypatch):
    import pipeline.feishu_sync as feishu

    calls = []

    def api(verb, path, body=None):
        calls.append((verb, path, body))
        if verb == "GET":
            return {"items": [{
                "record_id": "r1",
                "fields": {"识别词": "小额通", "纠正词": "小鹅通", "上下文": "原句"},
            }]}
        return {"records": [{"record_id": "r2"}]}

    monkeypatch.setattr(feishu, "_api", api)
    client = CorrectionLexiconClient(base_token="base", table_id="table")
    envelope = client._run_openapi([
        "base", "+record-list", "--base-token", "base", "--table-id", "table",
    ])
    assert envelope["data"]["record_id_list"] == ["r1"]
    assert envelope["data"]["data"][0][:2] == ["小额通", "小鹅通"]

    created = client._run_openapi([
        "base", "+record-upsert", "--json", json.dumps({"识别词": "胖若来"}),
    ])
    assert created["data"]["record"]["record_id"] == "r2"
    assert calls[-1][2] == {"records": [{"fields": {"识别词": "胖若来"}}]}


def test_project_credentials_bypass_parent_lark_cli_identity(monkeypatch):
    import pipeline.correction_lexicon as lexicon

    monkeypatch.setattr(lexicon.config, "FEISHU_APP_ID", "cli_liveclip")
    monkeypatch.setattr(lexicon.config, "FEISHU_APP_SECRET", "secret_liveclip")
    monkeypatch.setattr(lexicon.shutil, "which", lambda _: "C:/tools/lark-cli.exe")
    client = CorrectionLexiconClient(base_token="base", table_id="table")
    monkeypatch.setattr(
        client, "_run_openapi",
        lambda args: {"ok": True, "data": {"transport": "project-openapi"}},
    )

    result = client._run_cli(["base", "+record-list"])

    assert result["data"]["transport"] == "project-openapi"


@pytest.mark.parametrize("committed", [False, True])
def test_batch_create_resumes_after_a_lost_response(tmp_path, monkeypatch, committed):
    from pipeline import correction_lexicon, feishu_sync

    monkeypatch.setattr(correction_lexicon.config, "FEISHU_APP_ID", "test")
    monkeypatch.setattr(correction_lexicon.config, "FEISHU_APP_SECRET", "test")
    posts = []
    remote = []

    def api(verb, path, body=None):
        if verb == "GET":
            return {"items": remote}
        token = path.split("?client_token=")[1]
        assert UUID(token).version == 4
        records = body["records"]
        posts.append((token, records))
        failed = len(posts) == 2
        if not failed or committed:
            for record in records:
                remote.append({"record_id": str(len(remote)), **record})
        if failed:
            raise feishu_sync.FeishuError("lost response")
        return {"records": records}

    monkeypatch.setattr(feishu_sync, "_api", api)
    client = CorrectionLexiconClient(base_token="base", table_id="table")
    original = client.fetch()
    proposal = {"lexiconFingerprint": original.fingerprint}
    contexts = {f"待查{i:03}": f"原句{i}" for i in range(116)}
    terms = list(contexts)
    path = tmp_path / "checkpoint.json"
    with pytest.raises(LexiconError, match="lost response"):
        PendingTermWrite(path, proposal).sync(
            client, original, terms, contexts=contexts, result_fingerprint="after")

    resumed = PendingTermWrite(path, proposal)
    live = client.fetch()
    reused_count = 100 if committed else 50
    assert len(live.entries) == reused_count
    assert resumed.baseline(live).fingerprint == original.fingerprint
    result = resumed.sync(client, live, terms, contexts=contexts, result_fingerprint="after")

    assert result["reused"] == terms[:reused_count]
    assert [len(records) for _, records in posts] == (
        [50, 50, 16] if committed else [50, 50, 50, 16])
    if not committed:
        assert posts[1] == posts[2]
    assert len(remote) == 116
    assert client.fetch().pending_contexts == contexts
    remote.append({**remote[0], "record_id": "dup"})
    with pytest.raises(LexiconError, match="重复"):
        resumed.baseline(client.fetch())
    remote.pop()
    remote.pop()
    post_count = len(posts)
    with pytest.raises(LexiconError, match="只有部分可见"):
        resumed.sync(client, client.fetch(), terms, contexts=contexts, result_fingerprint="after")
    assert len(posts) == post_count
