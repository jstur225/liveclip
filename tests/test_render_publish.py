from pathlib import Path

import pytest

import pipeline.feishu_sync as feishu
import pipeline.render as render


def test_publish_directory_is_date_then_batch_scoped(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "ROOT", tmp_path / "liveclip")

    first = render.publish_directory(
        "D:/material/same.mp4", "b20261025_145626_a8d8", "retest-one")
    second = render.publish_directory(
        "D:/other/different.mp4", "b20261025_150000_b9e9")

    assert first == (tmp_path / "liveclip" / "out" / "2026-10-25"
                     / "b20261025_145626_a8d8" / "retest-one")
    assert second == (tmp_path / "liveclip" / "out" / "2026-10-25"
                      / "b20261025_150000_b9e9")
    assert first != second


def test_publish_directory_uses_batch_date_not_render_date_or_source(tmp_path,
                                                                     monkeypatch):
    monkeypatch.setattr(render, "ROOT", tmp_path / "liveclip")

    output = render.publish_directory(
        "D:/material/20251231-old-source.mp4", "b20260102_030405_abcd")

    assert output == (tmp_path / "liveclip" / "out" / "2026-01-02"
                      / "b20260102_030405_abcd")


def test_publish_directory_rejects_batch_without_valid_date(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "ROOT", tmp_path / "liveclip")

    with pytest.raises(render.RenderGateError, match="无法提取日期"):
        render.publish_directory("D:/material/source.mp4", "batch-without-date")
    with pytest.raises(render.RenderGateError, match="无效日期"):
        render.publish_directory("D:/material/source.mp4", "b20260230_030405_abcd")


def test_project_relative_output_path_starts_with_project(tmp_path, monkeypatch):
    root = tmp_path / "liveclip"
    output = root / "out" / "source" / "24_title.mp4"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"video")
    monkeypatch.setattr(render, "ROOT", root)

    assert render.project_relative_output_path(output) == (
        "liveclip/out/source/24_title.mp4")


def test_publish_rendered_files_is_idempotent_for_same_content(tmp_path):
    source = tmp_path / "jobs" / "24_title.mp4"
    source.parent.mkdir()
    source.write_bytes(b"same-video")
    publish_dir = tmp_path / "out" / "source"

    first = render.publish_rendered_files({24: source}, [24], publish_dir)
    second = render.publish_rendered_files({24: source}, [24], publish_dir)

    assert first[24] == second[24]
    assert second[24].read_bytes() == b"same-video"

    source.write_bytes(b"different-video")
    with pytest.raises(render.RenderGateError, match="不同内容"):
        render.publish_rendered_files({24: source}, [24], publish_dir)


def test_write_rendered_paths_updates_only_path_and_verifies(monkeypatch):
    rows = [{
        "index": 24,
        "recordId": "rec-24",
        "renderedPath": "",
    }]
    calls = []
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _batch: rows)

    def update_records(updates):
        calls.extend(updates)
        rows[0]["renderedPath"] = updates[0]["fields"][feishu.COL_RENDERED_PATH]

    monkeypatch.setattr(feishu, "batch_update_record_fields", update_records)

    feishu.write_rendered_paths("b1", [{
        "index": 24,
        "recordId": "rec-24",
        "path": "D:/ai/liveclip/out/source/24_title.mp4",
    }])

    assert calls == [{
        "record_id": "rec-24",
        "fields": {"成片路径": "D:/ai/liveclip/out/source/24_title.mp4"},
    }]


def test_write_rendered_paths_rejects_relative_or_escaping_path(monkeypatch):
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _batch: [{
        "index": 1, "recordId": "rec-1", "renderedPath": "",
    }])

    for path in ["liveclip/out/1.mp4", "D:/ai/liveclip/out/../outside.mp4"]:
        with pytest.raises(feishu.FeishuError, match="本机绝对路径"):
            feishu.write_rendered_paths("b1", [{
                "index": 1, "recordId": "rec-1", "path": path,
            }])


def test_absolute_output_path_returns_resolved_absolute_posix(tmp_path):
    output = tmp_path / "out" / "source" / "24_title.mp4"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"video")

    assert render.absolute_output_path(output) == (
        (tmp_path / "out" / "source" / "24_title.mp4").resolve().as_posix())

    with pytest.raises(render.RenderGateError, match="成片文件不存在"):
        render.absolute_output_path(tmp_path / "out" / "missing.mp4")


def test_workflow_full_requires_matching_rendering_run_id():
    manifest = {"orchestration": {"runId": "run-1", "state": "rendering"}}
    assert render.workflow_full_authorized(manifest, "run-1") is True
    assert render.workflow_full_authorized(manifest, "run-2") is False
    assert render.workflow_full_authorized(
        {"orchestration": {"runId": "run-1", "state": "paused"}}, "run-1") is False


def test_workflow_render_isolates_one_item_failure(tmp_path, monkeypatch):
    calls = []

    def fake_render(_video, _source, plan_path, output, **_kwargs):
        item = render.read_json(Path(plan_path))[0]
        calls.append(item["index"])
        if item["index"] == 2:
            raise RuntimeError("clip failed")
        target = Path(output) / f"{item['index']:02d}_{item['title']}.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"video-{item['index']}".encode())

    monkeypatch.setattr(render, "render_clip", fake_render)
    monkeypatch.setattr(render, "_render_receipt_context", lambda *_: {
        "sourceVideoSha256": "video-fp",
        "semanticSourceSha256": "source-fp",
        "rendererSha256": "renderer-fp",
    })
    monkeypatch.setattr(render, "_probe_rendered_output", lambda _path: {
        "width": 1080, "height": 1920, "durationSec": 10.0,
        "frameRate": 30.0, "hasAudio": True,
    })
    failures = render.render_workflow_items(
        "source.mp4", tmp_path / "source.json",
        [{"index": 1, "title": "ok"}, {"index": 2, "title": "bad"},
         {"index": 3, "title": "still runs"}],
        tmp_path / "out", tmp_path / "plans")
    assert calls == [1, 2, 3]
    assert failures == [{"index": 2, "title": "bad", "error": "clip failed"}]


def test_workflow_resume_reuses_valid_receipt_without_rendering(tmp_path, monkeypatch):
    calls = []
    context = {
        "sourceVideoSha256": "video-fp",
        "semanticSourceSha256": "source-fp",
        "rendererSha256": "renderer-fp",
    }
    media = {
        "width": 1080, "height": 1920, "durationSec": 12.5,
        "frameRate": 30.0, "hasAudio": True,
    }

    def fake_render(_video, _source, plan_path, output, **_kwargs):
        item = render.read_json(Path(plan_path))[0]
        calls.append(item["index"])
        target = Path(output) / f"{item['index']:02d}_{item['title']}.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"complete-video")

    monkeypatch.setattr(render, "render_clip", fake_render)
    monkeypatch.setattr(render, "_render_receipt_context", lambda *_: context)
    monkeypatch.setattr(render, "_probe_rendered_output", lambda _path: media)
    plan = [{"index": 1, "title": "first", "renderPolicyVersion": "v1"}]
    out = tmp_path / "out"
    plans = tmp_path / "workflow-render-plans"

    first_audit = []
    assert render.render_workflow_items(
        "source.mp4", tmp_path / "source.json", plan, out, plans,
        resume_audit=first_audit) == []
    second_audit = []
    assert render.render_workflow_items(
        "source.mp4", tmp_path / "source.json", plan, out, plans,
        resume_audit=second_audit) == []

    assert calls == [1]
    assert first_audit[0]["action"] == "rendered"
    assert second_audit[0]["action"] == "reused"


def test_changed_item_plan_invalidates_only_its_receipt(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(render, "_render_receipt_context", lambda *_: {
        "sourceVideoSha256": "video-fp",
        "semanticSourceSha256": "source-fp",
        "rendererSha256": "renderer-fp",
    })
    monkeypatch.setattr(render, "_probe_rendered_output", lambda _path: {
            "width": 1080, "height": 1920, "durationSec": 8.0,
            "frameRate": 30.0, "hasAudio": True,
    })

    def fake_render(_video, _source, plan_path, output, **_kwargs):
        item = render.read_json(Path(plan_path))[0]
        calls.append((item["index"], item["title"]))
        target = Path(output) / f"{item['index']:02d}_{item['title']}.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item["title"].encode())

    monkeypatch.setattr(render, "render_clip", fake_render)
    out = tmp_path / "out"
    plans = tmp_path / "workflow-render-plans"
    first = [
        {"index": 1, "title": "same"},
        {"index": 2, "title": "old"},
    ]
    changed = [
        {"index": 1, "title": "same"},
        {"index": 2, "title": "new"},
    ]

    render.render_workflow_items("video", tmp_path / "source", first, out, plans)
    audit = []
    render.render_workflow_items(
        "video", tmp_path / "source", changed, out, plans,
        resume_audit=audit)

    assert calls == [(1, "same"), (2, "old"), (2, "new")]
    assert [item["action"] for item in audit] == ["reused", "rendered"]


def test_trusted_complete_report_can_seed_first_receipt(tmp_path, monkeypatch):
    output = tmp_path / "out" / "01_first.mp4"
    output.parent.mkdir()
    output.write_bytes(b"complete-video")
    monkeypatch.setattr(render, "_render_receipt_context", lambda *_: {
        "sourceVideoSha256": "video-fp",
        "semanticSourceSha256": "source-fp",
        "rendererSha256": "renderer-fp",
    })
    monkeypatch.setattr(render, "_probe_rendered_output", lambda _path: {
        "width": 1080, "height": 1920, "durationSec": 9.0,
        "frameRate": 30.0, "hasAudio": True,
    })
    monkeypatch.setattr(
        render, "render_clip",
        lambda *_args, **_kwargs: pytest.fail("trusted output should be reused"))
    audit = []

    failures = render.render_workflow_items(
        "video", tmp_path / "source", [{"index": 1, "title": "first"}],
        output.parent, tmp_path / "workflow-render-plans",
        trusted_outputs={1: {"file": output.name, "sizeBytes": output.stat().st_size}},
        resume_audit=audit)

    assert failures == []
    assert audit[0]["action"] == "reused"
    assert "补建凭证" in audit[0]["reason"]


def test_merge_render_failures_accepts_missing_indexes_and_prefers_real_error():
    failures = render._merge_render_failures(
        [{"index": 1, "title": "first"}, {"index": 2, "title": "second"}],
        [1, 2],
        [{"index": 2, "title": "second", "error": "node render failed"}],
    )

    assert failures == [
        {"index": 1, "title": "first", "error": "未生成成片文件"},
        {"index": 2, "title": "second", "error": "node render failed"},
    ]


def test_render_clip_keeps_one_log_per_plan(tmp_path, monkeypatch):
    captured = {}

    def fake_run(_cmd, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(render, "run_cmd", fake_run)
    render.render_clip(
        "source.mp4", "source.json", str(tmp_path / "plans" / "D2.json"),
        str(tmp_path / "out"))

    assert captured["log_file"] == tmp_path / "out" / "logs" / "D2.log"
