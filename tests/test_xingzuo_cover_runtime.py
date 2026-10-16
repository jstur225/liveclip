import base64
import hashlib
import importlib.util
import io
import json
import os
import sys
from pathlib import Path

import pytest
from PIL import Image


DEFAULT_RUNTIME = Path(
    os.environ.get(
        "XINGZUO_COVER_SKILL_DIR",
        r"D:\ai\hermes\.hermes-runtime\skills\creative\xingzuo-cover",
    )
) / "scripts" / "liveclip_cover_runtime.py"

pytestmark = pytest.mark.skipif(
    not DEFAULT_RUNTIME.is_file(),
    reason="external xingzuo-cover runtime is not installed",
)


def _runtime():
    old = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(DEFAULT_RUNTIME.parent))
    try:
        spec = importlib.util.spec_from_file_location(
            "xingzuo_cover_runtime_test", DEFAULT_RUNTIME)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = old


def _fingerprint(value):
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _png_base64():
    stream = io.BytesIO()
    Image.new("RGB", (300, 400), "purple").save(stream, format="PNG")
    return base64.b64encode(stream.getvalue()).decode("ascii")


def _task_state(tmp_path):
    source = tmp_path / "source.jpg"
    Image.new("RGB", (300, 400), "white").save(source, format="JPEG")
    task = {
        "schemaVersion": 1,
        "batchId": "batch-1",
        "provider": "xingzuo-cover",
        "contractVersion": 1,
        "items": [{
            "index": 1,
            "recordId": "rec-1",
            "videoTitle": "测试标题",
            "photoAssetId": "TEACHER-01",
            "sourcePhoto": str(source),
            "prompt": "生成3比4竖版封面。" * 20,
            "auxiliaryAssets": [],
            "outputDir": "covers/D1",
            "masterPath": "covers/D1/master.png",
            "uploadPath": "covers/D1/测试标题+IMG_0001.JPG",
            "provenancePath": "covers/D1/测试标题+IMG_0001.JPG.provenance.json",
            "visualQaPath": "covers/D1/visual-qa.json",
        }],
    }
    state = {
        "schemaVersion": 1,
        "batchId": "batch-1",
        "provider": "xingzuo-cover",
        "contractVersion": 1,
        "productionFingerprint": _fingerprint(task),
        "items": [{
            "index": 1,
            "recordId": "rec-1",
            "status": "pending",
            "attempts": [],
            "finalDecision": "",
            "outputDir": "covers/D1",
            "masterPath": "covers/D1/master.png",
            "uploadPath": "covers/D1/测试标题+IMG_0001.JPG",
            "provenancePath": "covers/D1/测试标题+IMG_0001.JPG.provenance.json",
            "visualQaPath": "covers/D1/visual-qa.json",
        }],
    }
    task_path = tmp_path / "cover-production-task.json"
    state_path = tmp_path / "cover-production-state.json"
    task_path.write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return task_path, state_path


def test_async_task_id_is_persisted_before_polling(tmp_path, monkeypatch):
    runtime = _runtime()
    task_path, state_path = _task_state(tmp_path)
    monkeypatch.setattr(runtime, "_settings", lambda: ("key", "https://api.test", "model"))

    class Response:
        status_code = 202

        def raise_for_status(self):
            pass

        def json(self):
            return {"task_id": "imgtask_123"}

    monkeypatch.setattr(runtime.requests, "post", lambda *args, **kwargs: Response())

    def poll(task_id, *_args, **_kwargs):
        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        attempt = persisted["items"][0]["attempts"][0]
        assert task_id == attempt["taskId"] == "imgtask_123"
        assert persisted["items"][0]["status"] == "awaiting_result"
        return {"data": [{"b64_json": _png_base64()}]}

    monkeypatch.setattr(runtime, "_poll", poll)

    result = runtime.generate_one(task_path, state_path, 1)

    assert result["status"] == "awaiting_visual_qa"
    assert result["attempts"][0]["taskId"] == "imgtask_123"
    assert (tmp_path / "covers" / "D1" / "attempt-1.png").is_file()


def test_synchronous_image_response_is_supported(tmp_path, monkeypatch):
    runtime = _runtime()
    task_path, state_path = _task_state(tmp_path)
    monkeypatch.setattr(runtime, "_settings", lambda: ("key", "https://api.test", "model"))

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": [{"b64_json": _png_base64()}]}

    monkeypatch.setattr(runtime.requests, "post", lambda *args, **kwargs: Response())

    result = runtime.generate_one(task_path, state_path, 1)

    assert result["status"] == "awaiting_visual_qa"
    assert result["attempts"][0]["taskId"] is None


def test_poll_timeout_recovers_same_task_without_resubmitting(tmp_path, monkeypatch):
    runtime = _runtime()
    task_path, state_path = _task_state(tmp_path)
    monkeypatch.setattr(runtime, "_settings", lambda: ("key", "https://api.test", "model"))
    submissions = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"task_id": "imgtask_resume"}

    def post(*args, **kwargs):
        submissions.append((args, kwargs))
        return Response()

    polls = iter([TimeoutError("temporary poll timeout"), {
        "data": [{"b64_json": _png_base64()}],
    }])
    monkeypatch.setattr(runtime.requests, "post", post)

    def poll(*_args, **_kwargs):
        result = next(polls)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(runtime, "_poll", poll)

    with pytest.raises(TimeoutError):
        runtime.generate_one(task_path, state_path, 1)
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["items"][0]["status"] == "awaiting_result"
    assert persisted["items"][0]["attempts"][0]["taskId"] == "imgtask_resume"

    recovered = runtime.generate_one(task_path, state_path, 1)

    assert recovered["status"] == "awaiting_visual_qa"
    assert len(recovered["attempts"]) == 1
    assert len(submissions) == 1


def test_technical_failure_cannot_be_relabelled_as_visual_retry(tmp_path):
    runtime = _runtime()
    task_path, state_path = _task_state(tmp_path)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["items"][0].update({
        "status": "technical_failed",
        "attempts": [{
            "attempt": 1,
            "status": "failed",
            "promptSha256": "technical",
            "lastError": "invalid image",
        }],
    })
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    revised = tmp_path / "revised.txt"
    revised.write_text("修订后的完整提示词。" * 20, encoding="utf-8")

    with pytest.raises(runtime.CoverRuntimeError, match="technical failures"):
        runtime.record_qa(
            task_path, state_path, 1, "retry", "图片无法解码", prompt_file=revised)


def test_api_review_rejection_is_a_hard_technical_failure(tmp_path, monkeypatch):
    runtime = _runtime()
    task_path, state_path = _task_state(tmp_path)
    monkeypatch.setattr(runtime, "_settings", lambda: ("key", "https://api.test", "model"))
    submissions = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"task_id": "imgtask_rejected"}

    def post(*args, **kwargs):
        submissions.append((args, kwargs))
        return Response()

    monkeypatch.setattr(runtime.requests, "post", post)
    monkeypatch.setattr(
        runtime, "_poll",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            runtime.CoverRuntimeError("Image task failed: rejected")),
    )

    with pytest.raises(runtime.CoverRuntimeError, match="rejected"):
        runtime.generate_one(task_path, state_path, 1)
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["items"][0]["status"] == "technical_failed"
    with pytest.raises(runtime.CoverRuntimeError, match="non-runnable technical state"):
        runtime.generate_one(task_path, state_path, 1)
    assert len(submissions) == 1


def test_visual_retry_requires_and_records_a_revised_prompt(tmp_path):
    runtime = _runtime()
    task_path, state_path = _task_state(tmp_path)
    attempt = tmp_path / "covers" / "D1" / "attempt-1.png"
    attempt.parent.mkdir(parents=True)
    Image.new("RGB", (300, 400), "navy").save(attempt, format="PNG")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["items"][0].update({
        "status": "awaiting_visual_qa",
        "attempts": [{
            "attempt": 1,
            "status": "awaiting_visual_qa",
            "promptSha256": "original-prompt-hash",
            "outputPath": "covers/D1/attempt-1.png",
            "outputSha256": hashlib.sha256(attempt.read_bytes()).hexdigest(),
        }],
    })
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    revised = tmp_path / "revised.txt"
    revised.write_text("修订后的完整提示词，明确纠正手部和文字问题。" * 12, encoding="utf-8")

    result = runtime.record_qa(
        task_path, state_path, 1, "retry", "第一次成图文字错误", prompt_file=revised)

    assert result["status"] == "pending"
    assert result["attempts"][0]["status"] == "visual_rejected"
    assert result["attempts"][0]["visualQa"]["decision"] == "retry"
    assert result["nextPrompt"] == revised.read_text(encoding="utf-8")


def test_third_visual_failure_is_exported_with_warning(tmp_path):
    runtime = _runtime()
    task_path, state_path = _task_state(tmp_path)
    attempt = tmp_path / "covers" / "D1" / "attempt-3.png"
    attempt.parent.mkdir(parents=True)
    Image.new("RGB", (300, 400), "navy").save(attempt, format="PNG")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["items"][0].update({
        "status": "awaiting_visual_qa",
        "attempts": [
            {"attempt": 1, "status": "failed", "promptSha256": "one"},
            {"attempt": 2, "status": "failed", "promptSha256": "two"},
            {
                "attempt": 3,
                "status": "awaiting_visual_qa",
                "promptSha256": "three",
                "outputPath": "covers/D1/attempt-3.png",
                "outputSha256": hashlib.sha256(attempt.read_bytes()).hexdigest(),
            },
        ],
    })
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    result = runtime.record_qa(
        task_path, state_path, 1, "retry", "手部仍有轻微异常", warnings=[])

    assert result["finalDecision"] == "accepted_after_max_attempts"
    assert (tmp_path / "covers" / "D1" / "master.png").is_file()
    assert (tmp_path / "covers" / "D1" / "测试标题+IMG_0001.JPG").is_file()
    qa = json.loads(
        (tmp_path / "covers" / "D1" / "visual-qa.json").read_text(encoding="utf-8"))
    assert qa["decision"] == "accepted_after_max_attempts"
    assert "手部仍有轻微异常" in qa["warnings"]
