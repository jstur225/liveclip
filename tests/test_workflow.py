import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import pipeline.core.job as job_state
import pipeline.config as config
import pipeline.workflow as workflow
import pipeline.feishu_sync as feishu
from pipeline.core.utils import read_json, write_json


@pytest.fixture
def isolated_jobs(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    source_manifest = tmp_path / "workspace" / "raw" / "source-manifest.json"
    monkeypatch.setattr(job_state, "JOBS_DIR", jobs)
    monkeypatch.setattr(job_state, "SOURCE_MANIFEST", source_manifest)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: False)
    return jobs


def _job(isolated_jobs, stage="created", state="ingested"):
    source = isolated_jobs.parent / "source.mp4"
    source.write_bytes(b"short-test-material")
    manifest = job_state.create_job(str(source))
    batch_id = manifest["batchId"]
    orchestration = workflow._orchestration(manifest)
    orchestration["state"] = state
    job_state.update_manifest(batch_id, stage=stage, orchestration=orchestration)
    return batch_id, job_state.job_dir(batch_id)


@pytest.mark.parametrize("failed_command", [None, "python -m pipeline.correct_agent apply --dry-run"])
def test_incident_cli_preserves_original_failure(
        isolated_jobs, monkeypatch, capsys, failed_command):
    batch_id, directory = _job(isolated_jobs, "transcribed", "correcting")

    def forbidden(*args, **kwargs):
        pytest.fail("incident registration must not invoke cover writeback")

    monkeypatch.setattr(workflow, "writeback", forbidden)
    argv = ["workflow", "incident", "--job", batch_id, "--step", "correct",
            "--message", "U0029 similarity 0.50", "--exit-code", "1", "--json"]
    if failed_command is not None:
        argv.extend(["--command", failed_command])
    monkeypatch.setattr(sys, "argv", argv)
    workflow.main()
    result = json.loads(capsys.readouterr().out)
    incident = read_json(directory / "incidents" / result["incidentId"] / "incident.json")
    assert incident["failedStep"] == "correct"
    assert incident["message"] == "U0029 similarity 0.50"
    assert incident["command"] == (failed_command or "")
    assert incident["exitCode"] == 1
    assert incident["resumeState"] == "correcting"
    manifest = job_state.read_manifest(batch_id)
    assert manifest["orchestration"]["state"] == "needs_codex"
    assert manifest["stage"] == "transcribed"
    assert manifest["error"] == incident["message"]


def test_batch_ids_keep_date_prefix_and_use_random_entropy():
    values = {job_state.new_batch_id() for _ in range(100)}
    assert len(values) == 100
    assert all(re.fullmatch(r"b\d{8}_\d{6}_[0-9a-f]{12}", value)
               for value in values)


@pytest.mark.parametrize("state", ["archived", "completed"])
def test_closed_history_never_resumes_or_validates_obsolete_source(isolated_jobs, monkeypatch, state):
    batch_id, directory = _job(isolated_jobs, "awaiting_selection", state)
    manifest = job_state.read_manifest(batch_id)
    manifest["closure"] = {"reason": "已被替代" if state == "archived" else "人工交付完成"}
    write_json(directory / "manifest.json", manifest)

    def forbidden(*args, **kwargs):
        pytest.fail("closed history must not validate obsolete source or operate on Feishu")

    monkeypatch.setattr(workflow, "_validate_transcription_duration", forbidden)
    monkeypatch.setattr(feishu, "freeze_selection", forbidden)
    before = (directory / "manifest.json").read_bytes()
    assert workflow.next_action(batch_id)["action"] == "complete"
    for event in ("continue", "stop", "selection_done", "subtitles_done"):
        assert workflow.signal(batch_id, event)["action"] == "complete"
    assert workflow.retry(batch_id)["action"] == "complete"
    assert workflow.status(batch_id)["closure"]["reason"] == manifest["closure"]["reason"]
    workflow.reconcile(batch_id)
    assert (directory / "manifest.json").read_bytes() == before


def test_pending_history_review_waits_without_starting_production(isolated_jobs, monkeypatch):
    batch_id, directory = _job(isolated_jobs, "corrected", "pending_review")

    def forbidden(*args, **kwargs):
        pytest.fail("pending history must not resume production")

    monkeypatch.setattr(workflow, "_validate_transcription_duration", forbidden)
    before = (directory / "manifest.json").read_bytes()
    assert workflow.next_action(batch_id)["waitingFor"] == "controller"
    for event in ("continue", "stop", "selection_done", "subtitles_done"):
        assert workflow.signal(batch_id, event)["action"] == "wait_human"
    assert workflow.retry(batch_id)["action"] == "wait_human"
    assert workflow.status(batch_id)["waitingFor"] == "controller"
    assert (directory / "manifest.json").read_bytes() == before


def test_concurrent_job_creation_keeps_every_source_registration(isolated_jobs):
    source = isolated_jobs.parent / "concurrent.mp4"
    source.write_bytes(b"concurrent-material")

    with ThreadPoolExecutor(max_workers=8) as executor:
        manifests = list(executor.map(
            lambda _: job_state.create_job(str(source)), range(24)))

    batch_ids = {item["batchId"] for item in manifests}
    registrations = read_json(job_state.SOURCE_MANIFEST)
    assert len(batch_ids) == 24
    assert {item["batchId"] for item in registrations} == batch_ids
    assert all((isolated_jobs / batch_id / "manifest.json").is_file()
               for batch_id in batch_ids)


def test_ingest_returns_stable_command_and_persists_origin(isolated_jobs):
    source = isolated_jobs.parent / "clip.mp4"
    source.write_bytes(b"material")
    result = workflow.ingest(str(source), '{"messageId":"om_1","chatId":"oc_1"}')
    assert result["action"] == "command"
    assert result["command"]["argv"][-2:] == ["--job", result["batchId"]]
    manifest = job_state.read_manifest(result["batchId"])
    assert manifest["orchestration"]["origin"]["messageId"] == "om_1"
    assert manifest["orchestration"]["sourceFingerprint"]["sha256"]
    assert manifest["coverPipeline"] == {
        "provider": "xingzuo-cover", "contractVersion": 1, "enabled": True,
    }


def test_ingest_reads_origin_file_and_normalizes_material_metadata(isolated_jobs):
    source = isolated_jobs.parent / "live.mp4"
    source.write_bytes(b"live-material")
    metadata = isolated_jobs.parent / "live.mp4.meta.json"
    write_json(metadata, {
        "messageId": "om_video",
        "instructionMessageId": "om_instruction",
        "instructionText": "下载并开始跑选题，这批是9月10日晚的直播素材",
        "materialType": "直播素材｜0910晚间",
    })

    result = workflow.ingest(str(source), str(metadata))

    origin = job_state.read_manifest(result["batchId"])["orchestration"]["origin"]
    assert origin["messageId"] == "om_video"
    assert origin["instructionMessageId"] == "om_instruction"
    assert origin["materialType"] == "直播素材｜0910晚间"
    assert "materialNote" not in origin
    assert "raw" not in origin


def test_ingest_rejects_unknown_material_type(isolated_jobs):
    source = isolated_jobs.parent / "unknown.mp4"
    source.write_bytes(b"unknown-material")

    with pytest.raises(workflow.WorkflowError, match="素材类型必须以"):
        workflow.ingest(str(source), '{"materialType":"采访素材"}')


def test_ingest_infers_category_when_instruction_only_contains_type(isolated_jobs):
    source = isolated_jobs.parent / "spoken.mp4"
    source.write_bytes(b"spoken-material")
    instruction = "下载跑选题，这一批是口播素材"

    result = workflow.ingest(
        str(source), json.dumps({"instructionText": instruction}, ensure_ascii=False))

    origin = job_state.read_manifest(result["batchId"])["orchestration"]["origin"]
    assert origin["materialType"] == "口播素材"
    assert "materialNote" not in origin


def test_ingest_folds_legacy_note_into_single_material_type(isolated_jobs):
    source = isolated_jobs.parent / "legacy-note.mp4"
    source.write_bytes(b"legacy-note-material")

    result = workflow.ingest(str(source), json.dumps({
        "materialType": "直播素材",
        "materialNote": "9月10日晚的直播素材",
    }, ensure_ascii=False))

    origin = job_state.read_manifest(result["batchId"])["orchestration"]["origin"]
    assert origin["materialType"] == "直播素材｜9月10日晚"
    assert "materialNote" not in origin


def test_ingest_rejects_instruction_without_material_type(isolated_jobs):
    source = isolated_jobs.parent / "missing-type.mp4"
    source.write_bytes(b"missing-type-material")

    with pytest.raises(workflow.WorkflowError, match="指令缺少可识别的素材类型"):
        workflow.ingest(
            str(source),
            json.dumps({"instructionText": "下载并开始跑选题"}, ensure_ascii=False))


def test_next_maps_stages_to_only_supported_actions(isolated_jobs):
    batch_id, directory = _job(isolated_jobs)
    first = workflow.next_action(batch_id)
    assert first["action"] == "command"
    assert first["step"] == "transcribe"
    job_state.update_manifest(batch_id, stage="transcribed")
    second = workflow.next_action(batch_id)
    assert second["action"] == "agent_task"
    assert second["taskFile"].endswith("correction-task.md")
    assert second["applyCommand"]["background"] is True
    assert second["applyCommand"]["resume"] is False

    job_state.update_manifest(batch_id, stage="corrected")
    lexical_audit = workflow.next_action(batch_id)
    assert lexical_audit["action"] == "agent_task"
    assert lexical_audit["step"] == "correction_audit"
    assert lexical_audit["taskFile"].endswith("correction-audit-task.md")
    assert lexical_audit["prepareCommand"]["argv"][2] == (
        "pipeline.correction_audit_agent")
    assert lexical_audit["applyCommand"]["background"] is True
    write_json(directory / "correction-audit-apply-checkpoint.json", {})
    assert workflow.next_action(batch_id)["applyCommand"]["resume"] is True

    write_json(directory / "correction-audit-report.json", {"appliedCount": 0})
    topics = workflow.next_action(batch_id)
    assert topics["action"] == "agent_task"
    assert topics["step"] == "topics"

    job_state.update_manifest(batch_id, stage="awaiting_selection", artifacts={"topics": 30})
    write_json(directory / "highlight-selection-audit.json", {"items": 30})
    waiting = workflow.next_action(batch_id)
    assert waiting["action"] == "wait_human"
    assert waiting["waitingFor"] == "teacher"


def test_next_rejects_legacy_transcript_duration_mismatch(isolated_jobs):
    batch_id, directory = _job(isolated_jobs, "transcribed", "correcting")
    write_json(directory / "semantic-source.json", {"result": {"utterances": [
        {"start_time": 0, "end_time": 137_100, "text": "wrong source"},
    ]}})
    manifest = job_state.read_manifest(batch_id)
    orchestration = workflow._orchestration(manifest)
    orchestration["origin"] = {"duration_ms": 600_005}
    job_state.update_manifest(
        batch_id, artifacts={"durationMs": 137_100},
        orchestration=orchestration)

    with pytest.raises(workflow.WorkflowError, match="转录产物与源素材时长不一致"):
        workflow.next_action(batch_id)


def test_reconcile_rejects_timeline_past_media_end(isolated_jobs):
    batch_id, directory = _job(
        isolated_jobs, "awaiting_selection", "waiting_topic_review")
    write_json(directory / "semantic-source.json", {"result": {"utterances": [
        {"start_time": 0, "end_time": 598_300, "text": "wrong source"},
    ]}})
    job_state.update_manifest(batch_id, artifacts={
        "durationMs": 598_300,
        "mediaDurationMs": 537_149,
    })

    with pytest.raises(workflow.WorkflowError, match="超过素材时长"):
        workflow.reconcile(batch_id)


def test_duration_override_allows_confirmed_trailing_silence(isolated_jobs):
    batch_id, directory = _job(isolated_jobs, "transcribed", "correcting")
    write_json(directory / "semantic-source.json", {"result": {"utterances": [
        {"start_time": 0, "end_time": 80_000, "text": "short speech"},
    ]}})
    job_state.update_manifest(batch_id, artifacts={
        "durationMs": 80_000,
        "mediaDurationMs": 100_000,
        "durationValidation": {
            "mediaDurationMs": 100_000,
            "transcriptEndMs": 80_000,
            "targeted": False,
            "overrideApplied": True,
        },
    })

    result = workflow.next_action(batch_id)

    assert result["step"] == "correct"


def test_next_rejects_semantic_source_provenance_mismatch(isolated_jobs):
    batch_id, directory = _job(isolated_jobs, "transcribed", "correcting")
    manifest = job_state.read_manifest(batch_id)
    orchestration = workflow._orchestration(manifest)
    orchestration["sourceFingerprint"] = {"sha256": "expected-sha"}
    job_state.update_manifest(
        batch_id,
        artifacts={"durationMs": 99_000, "mediaDurationMs": 100_000},
        orchestration=orchestration)
    write_json(directory / "semantic-source.json", {"result": {
        "utterances": [
            {"start_time": 0, "end_time": 99_000, "text": "same duration"},
        ],
        "sourceProvenance": {
            "path": manifest["sourcePath"],
            "sha256": "different-sha",
            "mediaDurationMs": 100_000,
        },
    }})

    with pytest.raises(workflow.WorkflowError, match="实际输入 SHA256"):
        workflow.next_action(batch_id)


def test_verified_source_replacement_preserves_asr_provenance(tmp_path):
    original = tmp_path / "original.mov"
    active = tmp_path / "replacement.mp4"
    active.write_bytes(b"replacement")
    fingerprint = workflow._source_fingerprint(active)
    provenance = {"path": str(original), "sha256": "original-sha",
                  "mediaDurationMs": 100_000}
    write_json(tmp_path / "semantic-source.json", {"result": {
        "sourceProvenance": provenance,
        "utterances": [{"start_time": 0, "end_time": 99_000}],
    }})
    manifest = {
        "sourcePath": str(active),
        "orchestration": {
            "sourceFingerprint": fingerprint,
            "sourceReplacement": {
                "transcriptionSource": provenance,
                "activeSource": {"path": str(active), "fingerprint": fingerprint,
                                 "mtimeNs": active.stat().st_mtime_ns,
                                 "mediaDurationMs": 100_012},
            },
        },
    }
    workflow._validate_transcription_duration(manifest, tmp_path)

    write_json(tmp_path / "semantic-source.json", {"result": {
        "sourceProvenance": {**provenance, "sha256": "unexpected-sha"},
    }})
    with pytest.raises(workflow.WorkflowError, match="实际输入路径"):
        workflow._validate_transcription_duration(manifest, tmp_path)

    active.write_bytes(b"changed")
    with pytest.raises(workflow.WorkflowError, match="替换素材与已核验登记不一致"):
        workflow._validate_transcription_duration(manifest, tmp_path)


@pytest.mark.parametrize('selected_status', ['选中', '老师通过'])
def test_selection_freeze_preserves_pending_and_deduplicates_message(isolated_jobs,
                                                                          monkeypatch, selected_status):
    batch_id, directory = _job(isolated_jobs, "awaiting_selection", "waiting_topic_review")
    write_json(directory / "feishu-rows.json", {"batchId": batch_id, "rows": [
        {"index": 1, "status": selected_status},
        {"index": 2, "status": "待选"},
        {"index": 3, "status": "弃选"},
    ]})
    monkeypatch.setattr(workflow, "feishu_configured", lambda: False)
    result = workflow.signal(batch_id, "selection_done", "om_selection")
    assert result["action"] == "wait_human"
    assert job_state.read_manifest(batch_id)["orchestration"]["selectedIndexes"] == [1]
    rows = read_json(directory / "feishu-rows.json")["rows"]
    assert rows[0]["productionProgress"] == "待真人剪辑审字幕"
    assert rows[0]['status'] == selected_status
    assert [row["status"] for row in rows[1:]] == ["待选", "弃选"]
    assert all("productionProgress" not in row for row in rows[1:])

    duplicate = workflow.signal(batch_id, "selection_done", "om_selection")
    assert duplicate["duplicate"] is True


def test_semantic_duplicate_selection_with_new_message_id_does_not_create_incident(
        isolated_jobs):
    batch_id, directory = _job(
        isolated_jobs, "awaiting_selection", "validating_subtitles")
    write_json(directory / "feishu-rows.json", {"batchId": batch_id, "rows": [
        {"index": 1, "status": "选中"},
        {"index": 2, "status": "弃选"},
    ]})
    manifest = job_state.read_manifest(batch_id)
    orchestration = workflow._orchestration(manifest)
    orchestration["selectedIndexes"] = [1]
    job_state.update_manifest(batch_id, orchestration=orchestration)

    result = workflow.signal(batch_id, "selection_done", "om_new_duplicate")

    assert result["action"] == "command"
    assert result["semanticDuplicate"] is True
    current = job_state.read_manifest(batch_id)
    assert current["status"] == "ok"
    assert current["orchestration"]["state"] == "validating_subtitles"
    assert current["orchestration"]["processedEvents"][-1]["outcome"] == (
        "semantic_duplicate")


def test_out_of_order_signal_is_nonfatal_and_recorded(isolated_jobs):
    batch_id, _ = _job(isolated_jobs, "transcribed", "correcting")

    result = workflow.signal(batch_id, "subtitles_done", "om_too_early")

    assert result["action"] == "wait_human"
    assert result["ignored"] is True
    current = job_state.read_manifest(batch_id)
    assert current["status"] == "ok"
    assert current["orchestration"]["state"] == "correcting"
    assert current["orchestration"]["processedEvents"][-1]["outcome"] == "ignored"


def test_stop_continue_preserves_resume_state(isolated_jobs):
    batch_id, _ = _job(isolated_jobs, "transcribed", "correcting")
    stopped = workflow.signal(batch_id, "stop", "stop-1")
    assert stopped["state"] == "paused"
    resumed = workflow.signal(batch_id, "continue", "continue-1")
    assert resumed["state"] == "correcting"


def test_cloud_progress_mapping_covers_every_production_state():
    assert workflow.CLOUD_PROGRESS_BY_STATE == {
        "monthly_review": "待真人剪辑审字幕",
        "waiting_topic_review": "待老师选题",
        "rendering_review_drafts": "待老师选题",
        "preparing_review_drafts": "待老师选题",
        "planning_review_draft_stickers": "待老师选题",
        "planning_review_draft_titles": "待老师选题",
        "waiting_subtitle_edit": "待真人剪辑审字幕",
        "validating_subtitles": "终稿校验中",
        "laying_out_titles": "标题排版中",
        "detecting_pauses": "视频渲染中",
        "planning_teacher_stickers": "视频渲染中",
        "rendering": "视频渲染中",
        "cover_pipeline_paused": "视频已完成·封面暂停",
        "planning_covers": "封面生成中",
        "selecting_covers": "封面生成中",
        "generating_covers": "封面生成中",
        "layout_review_required": "需人工处理",
        "writing_back": "结果回写中",
        "completed": "已完成",
        "needs_codex": "需人工处理",
    }


def test_review_draft_sidecar_never_precedes_teacher_selection(isolated_jobs, monkeypatch):
    from pipeline import review_draft, review_draft_sticker, subtitle_recheck
    batch_id, directory = _job(isolated_jobs, "awaiting_selection", "waiting_topic_review")
    job_state.update_manifest(batch_id, isolated_topics={"version": 1, "enabled": True, "humanTopicReview": True,
        "reviewDraft": dict(review_draft.POLICY)}, artifacts={"topics": 2})
    monkeypatch.setattr(subtitle_recheck, "enabled", lambda *a: False)
    def forbidden(*a):
        pytest.fail("main route must not inspect or wait for review drafts")
    monkeypatch.setattr(review_draft, "artifact_is_current", forbidden)
    monkeypatch.setattr(review_draft_sticker, "ready", forbidden)
    action = workflow.next_action(batch_id)
    assert action["action"] == "wait_human" and action["waitingFor"] == "teacher"
    assert "草稿" not in action["replyText"]
    assert job_state.read_manifest(batch_id)["stage"] == "awaiting_selection"
    assert not (directory / "subtitle-approved-plan.json").exists()


def test_selection_does_not_wait_for_unfinished_sidecar_even_in_legacy_state(isolated_jobs, monkeypatch):
    from pipeline import review_draft, subtitle_recheck
    batch_id, _ = _job(isolated_jobs, "awaiting_selection", "rendering_review_drafts")
    job_state.update_manifest(batch_id, isolated_topics={"version": 1, "enabled": True, "humanTopicReview": True,
        "reviewDraft": dict(review_draft.POLICY)})
    monkeypatch.setattr(subtitle_recheck, "enabled", lambda *a: False)
    monkeypatch.setattr(workflow, "_local_freeze", lambda *a: [1])
    monkeypatch.setattr(review_draft, "artifact_is_current", lambda *a: pytest.fail("draft must not gate selection"))
    workflow.signal(batch_id, "selection_done", "selection-without-draft")
    manifest = job_state.read_manifest(batch_id)
    assert manifest["orchestration"]["selectedIndexes"] == [1]
    assert manifest["orchestration"]["state"] == "waiting_subtitle_edit"


def test_new_ingest_does_not_enable_experimental_review_drafts(isolated_jobs, monkeypatch):
    monkeypatch.setenv("LIVECLIP_ISOLATED_TOPICS_ENABLED", "true")
    source = isolated_jobs.parent / "new-source.mp4"
    source.write_bytes(b"material")
    action = workflow.ingest(str(source), json.dumps({"messageId": "sidecar-opt-in", "materialType": "直播素材"}))
    manifest = job_state.read_manifest(action["batchId"])
    assert "reviewDraft" not in manifest["isolatedTopics"]
    assert manifest["orchestration"]["workflowVersion"] == "v2-test"


def test_layout_ready_detects_no_speech_before_hermes_render(
        isolated_jobs, monkeypatch):
    import pipeline.speech_activity as speech_activity
    import pipeline.teacher_sticker as teacher_sticker

    batch_id, _ = _job(isolated_jobs, "layout_ready", "laying_out_titles")
    monkeypatch.setattr(
        speech_activity, "artifact_is_current", lambda *_args, **_kwargs: False)

    detection = workflow.next_action(batch_id)

    assert detection["action"] == "command"
    assert detection["state"] == "detecting_pauses"
    assert detection["step"] == "speech_activity"
    assert detection["command"]["argv"][2] == "pipeline.speech_activity"
    assert "不生成成片" in detection["replyText"]

    monkeypatch.setattr(
        speech_activity, "artifact_is_current", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        teacher_sticker, "artifact_is_current", lambda *_args, **_kwargs: False)
    sticker_layout = workflow.next_action(batch_id)
    assert sticker_layout["action"] == "agent_task"
    assert sticker_layout["state"] == "planning_teacher_stickers"
    assert sticker_layout["step"] == "teacher_sticker_layout"
    assert sticker_layout["prepareCommand"]["argv"][2] == "pipeline.teacher_sticker"
    assert sticker_layout["prepareCommand"]["argv"][3] == "prepare"
    assert sticker_layout["proposalFile"].endswith("teacher-sticker-proposals.json")

    monkeypatch.setattr(
        teacher_sticker, "artifact_is_current", lambda *_args, **_kwargs: True)
    rendering = workflow.next_action(batch_id)
    assert rendering["action"] == "command"
    assert rendering["state"] == "rendering"
    assert rendering["step"] == "render_full"
    assert rendering["command"]["background"] is True


def test_subtitle_readback_runs_speech_detection_first(isolated_jobs, monkeypatch):
    import pipeline.speech_activity as speech_activity

    batch_id, directory = _job(
        isolated_jobs, "awaiting_selection", "validating_subtitles")
    write_json(directory / "highlight-selection-audit.json", {"items": 1})
    manifest = job_state.read_manifest(batch_id)
    orchestration = workflow._orchestration(manifest)
    orchestration["selectedIndexes"] = [1]
    job_state.update_manifest(batch_id, orchestration=orchestration)
    monkeypatch.setattr(
        speech_activity, "artifact_is_current", lambda *_args, **_kwargs: False)

    detection = workflow.next_action(batch_id)
    assert detection["step"] == "speech_activity"
    assert detection["state"] == "validating_subtitles"

    monkeypatch.setattr(
        speech_activity, "artifact_is_current", lambda *_args, **_kwargs: True)
    readback = workflow.next_action(batch_id)
    assert readback["step"] == "subtitle_readback"


def test_legacy_placeholder_source_is_blocked_before_layout(isolated_jobs):
    batch_id, directory = _job(
        isolated_jobs, "subtitle_approved", "laying_out_titles")
    manifest = job_state.read_manifest(batch_id)
    manifest["sourcePath"] = f"feishu-legacy:{batch_id}"
    write_json(directory / "manifest.json", manifest)

    with pytest.raises(workflow.WorkflowError, match="没有真实源视频路径"):
        workflow.next_action(batch_id)


def test_retest_alias_requires_new_approved_request_without_archiving_parent(isolated_jobs, monkeypatch):
    from pipeline import render_tasks
    batch_id, directory = _job(isolated_jobs, "completed", "completed")
    (directory / "out").mkdir()
    old = directory / "out" / "old.mp4"
    old.write_bytes(b"old-video")
    before = (directory / "manifest.json").read_bytes()
    calls = []
    def prepare(batch, records, request, **kwargs):
        calls.append((batch, records, request, kwargs))
        return {"batchId": "isolated-child"}
    monkeypatch.setattr(render_tasks, "prepare", prepare)
    result = workflow.prepare_record_retest(batch_id, "rec-one", "request-two", subtitles_approved=True)
    assert result["batchId"] == "isolated-child"
    assert calls == [(batch_id, ["rec-one"], "request-two", {
        "subtitles_approved": True, "dry_run": False, "rerender": True,
    })]
    assert old.read_bytes() == b"old-video"
    assert (directory / "manifest.json").read_bytes() == before


def test_prepare_fresh_retest_binds_one_old_record_after_timing_match(isolated_jobs):
    source_batch, source_dir = _job(isolated_jobs, "completed", "completed")
    fresh_batch, fresh_dir = _job(isolated_jobs, "corrected", "correcting")
    utterances = [
        {"start_time": 1000, "end_time": 2000, "text": "旧字"},
        {"start_time": 2100, "end_time": 3200, "text": "同一句"},
    ]
    write_json(source_dir / "semantic-source.json", {
        "result": {"utterances": utterances}})
    write_json(fresh_dir / "semantic-source.json", {
        "result": {"utterances": [
            {**utterances[0], "text": "新字"}, utterances[1]]}})
    write_json(fresh_dir / "correction-audit-report.json", {"appliedCount": 1})
    write_json(source_dir / "semantic-plan.json", [{
        "index": 2, "title": "目标", "startUtteranceIndex": 0,
        "endUtteranceIndex": 1,
    }])
    write_json(source_dir / "feishu-rows.json", {"rows": [
        {"index": 2, "recordId": "rec-two", "status": "选中",
         "title": "目标", "content": "[00:00:01] 新字"},
        {"index": 3, "recordId": "rec-three", "status": "选中"},
    ]})
    for batch_id in (source_batch, fresh_batch):
        manifest = job_state.read_manifest(batch_id)
        orchestration = workflow._orchestration(manifest)
        orchestration["sourceFingerprint"] = {"sha256": "same-media"}
        job_state.update_manifest(batch_id, orchestration=orchestration)

    result = workflow.prepare_fresh_record_retest(
        fresh_batch, source_batch, "rec-two")

    manifest = job_state.read_manifest(fresh_batch)
    assert result["step"] == "fresh_retest_prepared"
    assert result["action"] == "wait_human"
    assert manifest["stage"] == "awaiting_selection"
    assert manifest["orchestration"]["state"] == "waiting_subtitle_edit"
    assert manifest["orchestration"]["selectedIndexes"] == [2]
    assert manifest["orchestration"]["retest"]["sourceBatchId"] == source_batch
    assert read_json(fresh_dir / "semantic-plan.json")[0]["index"] == 2
    rows = read_json(fresh_dir / "feishu-rows.json")["rows"]
    assert [row["recordId"] for row in rows] == ["rec-two"]


def test_prepare_fresh_retest_rejects_changed_timing(isolated_jobs):
    source_batch, source_dir = _job(isolated_jobs, "completed", "completed")
    fresh_batch, fresh_dir = _job(isolated_jobs, "corrected", "correcting")
    write_json(source_dir / "semantic-source.json", {
        "result": {"utterances": [
            {"start_time": 1000, "end_time": 2000, "text": "旧字"}]}})
    write_json(fresh_dir / "semantic-source.json", {
        "result": {"utterances": [
            {"start_time": 1000, "end_time": 2100, "text": "新字"}]}})
    write_json(fresh_dir / "correction-audit-report.json", {"appliedCount": 0})
    for batch_id in (source_batch, fresh_batch):
        manifest = job_state.read_manifest(batch_id)
        orchestration = workflow._orchestration(manifest)
        orchestration["sourceFingerprint"] = {"sha256": "same-media"}
        job_state.update_manifest(batch_id, orchestration=orchestration)

    with pytest.raises(workflow.WorkflowError, match="逐句时间轴不一致"):
        workflow.prepare_fresh_record_retest(
            fresh_batch, source_batch, "rec-two")


def test_prepare_fresh_retest_accepts_audited_explicit_targeted_range(isolated_jobs):
    source_batch, source_dir = _job(isolated_jobs, "completed", "completed")
    fresh_batch, fresh_dir = _job(isolated_jobs, "corrected", "correcting")
    old_utterances = [
        {"start_time": 1000, "end_time": 2000, "text": "旧开头"},
        {"start_time": 2100, "end_time": 3000, "text": "旧结尾"},
    ]
    fresh_utterances = [
        {"start_time": 900, "end_time": 1200, "text": "上下文"},
        {"start_time": 1200, "end_time": 2200, "text": "新开头"},
        {"start_time": 2200, "end_time": 3400, "text": "新结尾"},
        {"start_time": 3400, "end_time": 4000, "text": "下一段"},
    ]
    write_json(source_dir / "semantic-source.json", {
        "result": {"utterances": old_utterances}})
    write_json(fresh_dir / "semantic-source.json", {"result": {
        "utterances": fresh_utterances,
        "sourceRange": {"startMs": 900, "endMs": 4000, "targeted": True},
    }})
    write_json(fresh_dir / "correction-audit-report.json", {"appliedCount": 0})
    write_json(source_dir / "semantic-plan.json", [{
        "index": 2, "title": "目标", "startUtteranceIndex": 0,
        "endUtteranceIndex": 1,
    }])
    write_json(source_dir / "feishu-rows.json", {"rows": [{
        "index": 2, "recordId": "rec-two", "status": "选中",
        "title": "目标", "content": "[00:00:01] 旧开头",
    }]})
    for batch_id in (source_batch, fresh_batch):
        manifest = job_state.read_manifest(batch_id)
        orchestration = workflow._orchestration(manifest)
        orchestration["sourceFingerprint"] = {"sha256": "same-media"}
        job_state.update_manifest(batch_id, orchestration=orchestration)

    workflow.prepare_fresh_record_retest(
        fresh_batch, source_batch, "rec-two", 1, 2)

    plan = read_json(fresh_dir / "semantic-plan.json")[0]
    audit = read_json(fresh_dir / "active-retest.json")
    assert (plan["startUtteranceIndex"], plan["endUtteranceIndex"]) == (1, 2)
    assert audit["timelineMapping"] == "targeted-explicit-utterance-range"
    assert audit["newUtteranceRange"] == {"start": 1, "end": 2}


def test_reconcile_routes_fresh_retest_progress_to_source_batch(isolated_jobs,
                                                                 monkeypatch):
    batch_id, _ = _job(isolated_jobs, "subtitle_approved", "laying_out_titles")
    manifest = job_state.read_manifest(batch_id)
    orchestration = workflow._orchestration(manifest)
    orchestration.update({
        "state": "laying_out_titles",
        "selectedIndexes": [5],
        "retest": {
            "active": True,
            "mode": "video_only",
            "sourceBatchId": "legacy-batch",
            "recordIds": ["rec-five"],
            "indexes": [5],
        },
    })
    job_state.update_manifest(batch_id, orchestration=orchestration)
    progress_calls = []
    monkeypatch.setattr(workflow, "feishu_configured", lambda: True)
    monkeypatch.setattr(
        feishu, "update_production_progress",
        lambda *args: progress_calls.append(args))
    monkeypatch.setattr(feishu, "cmd_mirror", lambda *_args: None)

    workflow.reconcile(batch_id)

    assert progress_calls == [(
        "legacy-batch", "标题排版中", "标题排版中", [5])]


def test_video_only_retest_stops_after_path_writeback_without_cover(isolated_jobs):
    batch_id, directory = _job(isolated_jobs, "rendered", "rendering")
    manifest = job_state.read_manifest(batch_id)
    orchestration = workflow._orchestration(manifest)
    orchestration["retest"] = {
        "active": True, "mode": "video_only", "indexes": [1],
        "recordIds": ["rec-one"],
    }
    job_state.update_manifest(batch_id, orchestration=orchestration)
    write_json(directory / "active-retest.json", {"index": 1})

    result = workflow.next_action(batch_id)

    current = job_state.read_manifest(batch_id)
    assert result["action"] == "complete"
    assert result["step"] == "video_retest_complete"
    assert current["stage"] == "completed"
    assert current["orchestration"]["retest"]["active"] is False
    assert not (directory / "cover-selector-task.json").exists()


def test_normal_batch_stops_after_render_without_entering_cover_pipeline(isolated_jobs):
    batch_id, directory = _job(isolated_jobs, "rendered", "rendering")
    # Even a stale selection artifact must not let Hermes cross the disabled gate.
    write_json(directory / "cover-template-selection.json", {"items": [{"index": 1}]})

    result = workflow.next_action(batch_id)

    current = job_state.read_manifest(batch_id)
    assert result["action"] == "wait_human"
    assert result["step"] == "cover_pipeline_paused"
    assert result["waitingFor"] == "controller"
    assert current["stage"] == "rendered"
    assert current["orchestration"]["state"] == "cover_pipeline_paused"
    assert not (directory / "cover-selector-task.md").exists()
    assert not (directory / "cover-production-task.md").exists()

    repeated = workflow.next_action(batch_id)
    assert repeated["action"] == "wait_human"
    assert repeated["step"] == "cover_pipeline_paused"
    assert repeated["syncCommand"]["argv"][2] == "pipeline.workflow"


def test_marked_batch_stays_paused_while_global_cover_gate_is_closed(
        isolated_jobs, monkeypatch):
    batch_id, directory = _job(isolated_jobs, "rendered", "rendering")
    job_state.update_manifest(batch_id, cover_pipeline={
        "provider": "xingzuo-cover", "contractVersion": 1, "enabled": True,
    })
    monkeypatch.setattr(config, "AUTO_COVER_PIPELINE_ENABLED", False)

    paused = workflow.next_action(batch_id)

    assert paused["action"] == "wait_human"
    assert paused["step"] == "cover_pipeline_paused"
    assert job_state.read_manifest(batch_id)["coverPipeline"]["enabled"] is True
    assert not (directory / "cover-planning-task.json").exists()


def test_global_cover_gate_pauses_generated_cover_before_upload(
        isolated_jobs, monkeypatch):
    batch_id, _ = _job(isolated_jobs, "cover_generated", "writing_back")
    job_state.update_manifest(batch_id, cover_pipeline={
        "provider": "xingzuo-cover", "contractVersion": 1, "enabled": True,
    })
    monkeypatch.setattr(config, "AUTO_COVER_PIPELINE_ENABLED", False)

    paused = workflow.next_action(batch_id)

    assert paused["action"] == "wait_human"
    assert paused["step"] == "cover_pipeline_paused"
    assert job_state.read_manifest(batch_id)["stage"] == "cover_generated"


def test_new_batch_routes_rendered_stage_to_provider_neutral_cover_tasks(
        isolated_jobs, monkeypatch):
    batch_id, directory = _job(isolated_jobs, "rendered", "rendering")
    job_state.update_manifest(batch_id, cover_pipeline={
        "provider": "xingzuo-cover", "contractVersion": 1, "enabled": True,
    })
    monkeypatch.setattr(config, "AUTO_COVER_PIPELINE_ENABLED", True)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: True)
    rows = [
        {"index": 1, "recordId": "r1", "status": "选中", "account": ["商学院商业号"], "cover": []},
        {"index": 2, "recordId": "r2", "status": "选中", "account": ["商学院商业号"],
         "cover": [{"file_token": "keep"}]},
        {"index": 3, "recordId": "r3", "status": "选中", "account": ["商学院商业号"], "cover": []},
    ]
    write_json(directory / "subtitle-approved-plan.json", rows[:2])
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _batch: rows)

    planning = workflow.next_action(batch_id)

    assert planning["action"] == "agent_task"
    assert planning["step"] == "cover_planning"
    assert planning["taskKind"] == "cover_planning"
    assert planning["skill"] == {"name": "xingzuo-cover", "contractVersion": 1}
    assert planning["prepareCommand"]["argv"][2] == "pipeline.xingzuo_cover"
    assert job_state.read_manifest(batch_id)["orchestration"]["coverRecordIds"] == ["r1"]
    assert "Hermes" not in json.dumps(planning, ensure_ascii=False)

    write_json(directory / "cover-production-task.json", {
        "skill": {"root": "X:/skill", "fingerprint": "skill-fp"},
        "runtimeScript": "X:/skill/scripts/liveclip_cover_runtime.py",
        "items": [{"index": 1}],
    })
    production = workflow.next_action(batch_id)

    assert production["action"] == "agent_task"
    assert production["step"] == "cover_generation"
    assert production["taskKind"] == "cover_production"
    assert production["skill"]["name"] == "xingzuo-cover"
    assert production["runnerCommand"]["argv"][-1].endswith(
        "cover-production-state.json")


@pytest.mark.parametrize("stage", ["rendered", "cover_generated"])
def test_third_layout_failure_pauses_workflow_even_with_a_previous_report(isolated_jobs, monkeypatch, stage):
    batch_id, directory = _job(isolated_jobs, stage, "generating_covers")
    monkeypatch.setattr(config, "AUTO_COVER_PIPELINE_ENABLED", True)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: True)

    def forbidden(*_args, **_kwargs):
        pytest.fail("a layout failure must stop before any Feishu access")

    monkeypatch.setattr(feishu, "fetch_remote_rows", forbidden)
    monkeypatch.setattr(feishu, "upload_image_to_feishu", forbidden)
    item = {"index": 1, "recordId": "r1", "status": "layout_review_required",
            "attempts": [{"outputPath": "covers/D1/attempt-3.png", "visualQa": {
                "layoutReview": {"passed": False, "reason": "三张卡不符合田字压角"},
            }}]}
    if stage == "cover_generated":
        item.update(status="completed", finalDecision="accepted_after_max_attempts",
                    attempts=[{}, {}, *item["attempts"]])
        write_json(directory / "cover-production-complete.json", {"items": [{"index": 1}]})
    write_json(directory / "cover-production-state.json", {"items": [item]})

    action = workflow.next_action(batch_id)

    assert action["action"] == "wait_human"
    assert action["step"] == "layout_review_required"
    assert action["waitingFor"] == "controller"
    assert action["blockedCovers"] == [{"index": 1, "recordId": "r1",
                                       "imagePath": "covers/D1/attempt-3.png",
                                       "reason": "三张卡不符合田字压角"}]
    manifest = job_state.read_manifest(batch_id)
    assert manifest["stage"] == stage
    assert manifest["orchestration"]["state"] == "layout_review_required"
    if stage == "cover_generated":
        assert workflow.writeback(batch_id)["action"] == "wait_human"


def test_live_lock_refuses_second_runner_and_stale_lock_recovers(isolated_jobs):
    batch_id, directory = _job(isolated_jobs)
    lock = directory / ".workflow.lock"
    write_json(lock, {"pid": 99999, "epoch": time.time()})
    with pytest.raises(workflow.WorkflowLocked):
        with workflow.workflow_lock(batch_id):
            pass
    write_json(lock, {"pid": 99999, "epoch": time.time() - workflow.LOCK_STALE_SECONDS - 1})
    with workflow.workflow_lock(batch_id):
        assert lock.exists()
    assert not lock.exists()


def test_incident_bundle_is_complete_and_retry_is_guarded(isolated_jobs):
    batch_id, directory = _job(isolated_jobs, "transcribed", "correcting")
    (directory / "semantic-source.json").write_text("{}", encoding="utf-8")
    job_state.update_manifest(batch_id, artifacts={"semanticSource": "semantic-source.json"})
    (directory / "logs").mkdir(exist_ok=True)
    (directory / "logs" / "step.log").write_text("tail", encoding="utf-8")
    result = workflow.create_incident(
        batch_id, "correct", "proposal invalid", "python -m pipeline.correct_agent apply", 3)
    incident = directory / "incidents" / result["incidentId"]
    payload = read_json(incident / "incident.json")
    assert payload["batchId"] == batch_id
    assert payload["failedStep"] == "correct"
    assert payload["exitCode"] == 3
    assert payload["artifactFingerprints"]["semanticSource"]["sha256"]
    assert (incident / "handoff.md").exists()
    assert (incident / "logs" / "step.log").exists()
    with pytest.raises(workflow.WorkflowError, match="Codex"):
        workflow.retry(batch_id)


def test_codex_can_resolve_only_matching_incident_and_preserves_audit(isolated_jobs):
    batch_id, directory = _job(
        isolated_jobs, "awaiting_selection", "validating_subtitles")
    manifest = job_state.read_manifest(batch_id)
    orchestration = workflow._orchestration(manifest)
    orchestration["selectedIndexes"] = [1]
    job_state.update_manifest(batch_id, orchestration=orchestration)
    incident_result = workflow.create_incident(batch_id, "signal", "late signal")

    with pytest.raises(workflow.WorkflowError, match="不匹配"):
        workflow.resolve_incident(batch_id, "inc-wrong", "should fail")

    result = workflow.resolve_incident(
        batch_id, incident_result["incidentId"], "semantic duplicate")
    current = job_state.read_manifest(batch_id)
    incident = read_json(
        directory / "incidents" / incident_result["incidentId"] / "incident.json")
    assert result["action"] == "command"
    assert current["status"] == "ok"
    assert current["error"] is None
    assert current["orchestration"]["state"] == "validating_subtitles"
    assert current["orchestration"]["incidentId"] is None
    assert set(current["orchestration"]["acceptedSignals"]) == {
        "selection_done", "subtitles_done"}
    assert incident["resolvedBy"] == "Codex"
    assert incident["resolvedState"] == "validating_subtitles"


def test_hermes_resolution_cli_preserves_human_wait_and_actual_actor(
        isolated_jobs, monkeypatch, capsys):
    batch_id, directory = _job(isolated_jobs, "planned", "waiting_topic_review")
    failure = workflow.create_incident(batch_id, "push", "readback failed")
    source_before = (isolated_jobs.parent / "source.mp4").read_bytes()
    monkeypatch.setattr(sys, "argv", [
        "workflow", "resolve-incident", "--job", batch_id,
        "--incident-id", failure["incidentId"], "--resolved-by", "Hermes",
        "--resolution", "Fixed readback parsing; regression passed; repairs/r1/report.md",
        "--json"])
    workflow.main()
    result = json.loads(capsys.readouterr().out)
    current = job_state.read_manifest(batch_id)
    incident_path = directory / "incidents" / failure["incidentId"]
    incident = read_json(incident_path / "incident.json")
    assert result["state"] == "waiting_topic_review"
    assert current["stage"] == "planned"
    assert current["orchestration"]["acceptedSignals"] == {}
    assert current["orchestration"]["incidentId"] is None
    assert incident["resolvedBy"] == "Hermes"
    assert incident["message"] == "readback failed"
    assert "regression passed" in incident["resolution"]
    assert "Hermes" in (incident_path / "handoff.md").read_text(encoding="utf-8")
    assert (isolated_jobs.parent / "source.mp4").read_bytes() == source_before


@pytest.mark.parametrize("resolved_by,resolution", [("Hermes", "  "), ("unknown", "fixed")])
def test_resolution_requires_actual_actor_and_nonempty_conclusion(
        isolated_jobs, resolved_by, resolution):
    batch_id, directory = _job(isolated_jobs, "transcribed", "correcting")
    failure = workflow.create_incident(batch_id, "correct", "failure")
    before = (directory / "manifest.json").read_bytes()
    with pytest.raises(workflow.WorkflowError, match="修复者"):
        workflow.resolve_incident(batch_id, failure["incidentId"], resolution,
                                  resolved_by=resolved_by)
    assert (directory / "manifest.json").read_bytes() == before


def test_codex_resolution_recovers_original_state_through_nested_incidents(
        isolated_jobs):
    batch_id, directory = _job(
        isolated_jobs, "awaiting_selection", "validating_subtitles")
    first = workflow.create_incident(batch_id, "reconcile", "Data not ready")
    second = workflow.create_incident(batch_id, "retry", "not marked safe")

    result = workflow.resolve_incident(
        batch_id, second["incidentId"], "read retry policy added")
    current = job_state.read_manifest(batch_id)
    resolved = read_json(
        directory / "incidents" / second["incidentId"] / "incident.json")

    assert result["state"] == "validating_subtitles"
    assert current["orchestration"]["state"] == "validating_subtitles"
    assert resolved["resumeStateSourceIncident"] == first["incidentId"]


def test_codex_can_recover_stale_completed_state_attached_to_render_incident(
        isolated_jobs):
    batch_id, directory = _job(isolated_jobs, "rendered", "rendering")
    incident_result = workflow.create_incident(
        batch_id, "reconcile", "Data not ready")
    manifest = job_state.read_manifest(batch_id)
    orchestration = workflow._orchestration(manifest)
    orchestration["state"] = "completed"
    job_state.update_manifest(batch_id, orchestration=orchestration)

    result = workflow.resolve_incident(
        batch_id, incident_result["incidentId"], "finish rendered retest")

    assert result["state"] == "rendering"
    assert job_state.read_manifest(batch_id)["orchestration"]["state"] == "rendering"


def test_codex_recovers_active_retest_from_stale_completed_resume_state(
        isolated_jobs):
    batch_id, directory = _job(
        isolated_jobs, "awaiting_selection", "completed")
    manifest = job_state.read_manifest(batch_id)
    orchestration = workflow._orchestration(manifest)
    orchestration["selectedIndexes"] = [1]
    orchestration["retest"] = {
        "active": True, "mode": "video_only", "indexes": [1],
        "recordIds": ["rec-one"],
    }
    job_state.update_manifest(batch_id, orchestration=orchestration)
    incident_result = workflow.create_incident(
        batch_id, "next", "选题已冻结，但尚未收到字幕精修好了信号")

    result = workflow.resolve_incident(
        batch_id, incident_result["incidentId"], "恢复活动重测断点")
    current = job_state.read_manifest(batch_id)
    resolved = read_json(
        directory / "incidents" / incident_result["incidentId"] / "incident.json")

    assert result["state"] == "validating_subtitles"
    assert current["orchestration"]["state"] == "validating_subtitles"
    assert resolved["resolvedState"] == "validating_subtitles"


@pytest.mark.parametrize("manual_cover_at", [None, "before_writeback", "during_upload"])
def test_result_writeback_preserves_existing_covers_and_is_idempotent(
        isolated_jobs, monkeypatch, manual_cover_at):
    batch_id, directory = _job(isolated_jobs, "cover_generated", "writing_back")
    cover = directory / "covers" / "D1" / "title+IMG_0001.JPG"
    cover.parent.mkdir(parents=True)
    cover.write_bytes(b"cover")
    write_json(directory / "cover-production-complete.json", {
        "batchId": batch_id,
        "provider": "xingzuo-cover",
        "contractVersion": 1,
        "items": [
        {"index": 1, "recordId": "r1",
         "uploadPath": "covers/D1/title+IMG_0001.JPG",
         "uploadSha256": hashlib.sha256(cover.read_bytes()).hexdigest(),
         "provider": "xingzuo-cover", "visualQaDecision": "passed"},
    ]})
    rows = [{"index": 1, "recordId": "r1", "status": "选中", "cover": []}]
    uploads = []
    attachments = []
    progress = []
    manual = [{"file_token": "manual"}]
    if manual_cover_at == "before_writeback":
        rows[0]["cover"] = manual

    def upload(path, *, batch_id):
        uploads.append(path)
        if manual_cover_at == "during_upload":
            rows[0]["cover"] = manual
        return "file-1"

    def attach(record_id, token, *, batch_id):
        attachments.append(record_id)
        rows[0]["cover"] = [{"file_token": token}]

    monkeypatch.setattr(workflow, "feishu_configured", lambda: True)
    monkeypatch.setattr(config, "AUTO_COVER_PIPELINE_ENABLED", True)
    monkeypatch.setattr(feishu, "fetch_remote_rows", lambda _batch: rows)
    monkeypatch.setattr(feishu, "upload_image_to_feishu", upload)
    monkeypatch.setattr(feishu, "update_record_cover", attach)
    monkeypatch.setattr(feishu, "update_production_progress",
                        lambda *args: progress.append(args))
    first = workflow.writeback(batch_id)
    second = workflow.writeback(batch_id)
    assert first["action"] == second["action"] == "complete"
    assert len(uploads) == (0 if manual_cover_at == "before_writeback" else 1)
    assert attachments == ([] if manual_cover_at else ["r1"])
    assert rows[0]["cover"] == (manual if manual_cover_at else [{"file_token": "file-1"}])
    assert progress[-1][1] == "已完成"
    assert job_state.read_manifest(batch_id)["stage"] == "completed"


def test_paused_cover_gate_refuses_direct_writeback(isolated_jobs, monkeypatch):
    batch_id, _ = _job(isolated_jobs, "cover_generated", "writing_back")
    monkeypatch.setattr(config, "AUTO_COVER_PIPELINE_ENABLED", False)
    monkeypatch.setattr(workflow, "feishu_configured", lambda: True)

    with pytest.raises(workflow.WorkflowError, match="当前暂停"):
        workflow.writeback(batch_id)
