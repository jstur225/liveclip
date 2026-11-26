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
    phases=[json.loads(line)['phase'] for line in state_path.with_suffix('.json.events.jsonl').read_text(encoding='utf-8').splitlines()]
    assert phases.index('paid_submission')<phases.index('poll_saved_task')<phases.index('download_and_validate')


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


def test_independent_review_gates_paid_submission_and_visual_pass(tmp_path, monkeypatch):
    from pipeline import cover_layout_review as reviewer
    from pipeline.core.utils import read_json, write_json

    runtime = _runtime()
    task_path, state_path = _task_state(tmp_path)
    task, state = read_json(task_path), read_json(state_path)
    task["layoutReviewVersion"] = reviewer.VERSION
    task["items"][0].update({
        "layoutSpec": {"name": "四角大字", "cardCount": [0, 0], "titleArea": "four-corners",
                       "geometry": "上下各两字，文字叠压人物，画面无卡片。"},
        "mainTitle": "测试标题", "subtitle": "安心示例", "informationCards": [],
        "prompt": "标题测试标题，副题安心示例。" + "保持人物清晰可辨，使用宋体并保持良好明度对比。" * 6,
    })
    state["productionFingerprint"] = _fingerprint(task)
    write_json(task_path, task)
    write_json(state_path, state)
    monkeypatch.setattr(runtime, "_review_module", lambda _: reviewer)
    monkeypatch.setattr(runtime, "_settings", lambda: ("key", "https://api.test", "model"))
    decisions = {"plan": False, "visual": False}
    sessions = {}

    def worker(directory, task_id, instructions, material, **_kwargs):
        kind = "visual" if "reviewImages" in material else "plan"
        if kind == "visual":
            assert material["reviewImages"][0].startswith("data:image/jpeg;base64,")
        else:
            assert "上下各两字" in material["prompt"]
        receipt = {"sessionId": f"fresh-{kind}", "executionPolicy": "fresh-hermes-no-tools-v1",
                   "inputFingerprint": reviewer.fingerprint({"instructions": instructions, "material": material}),
                   "reviewSubject": material["reviewSubject"],
                   "result": {"passed": decisions[kind], "reason": "版式审核结论"}}
        write_json(directory / "isolated-tasks" / f"{task_id}.json", receipt)
        sessions[kind] = receipt["sessionId"]
        return receipt

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": [{"b64_json": _png_base64()}]}

    submissions = []

    def submit(*_args, **kwargs):
        submissions.append(kwargs["data"]["prompt"])
        return Response()

    monkeypatch.setattr(reviewer, "run_task", worker)
    monkeypatch.setattr(runtime.requests, "post", submit)
    with pytest.raises(runtime.CoverRuntimeError, match="生图前独立版式审核退回"):
        runtime.generate_one(task_path, state_path, 1)
    assert not submissions

    decisions["plan"] = True
    runtime.generate_one(task_path, state_path, 1)
    assert len(submissions) == 1
    with pytest.raises(runtime.CoverRuntimeError, match="独立成图审核未通过"):
        runtime.record_qa(task_path, state_path, 1, "pass", "检查完成")
    assert not (tmp_path / task["items"][0]["masterPath"]).exists()

    decisions["visual"] = True
    progress = runtime.record_qa(task_path, state_path, 1, "pass", "检查完成")
    assert progress["finalDecision"] == "passed"
    assert sessions["plan"] != sessions["visual"]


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


@pytest.mark.parametrize(("layout_passed", "verdict"), [(None, "retry"), (True, "retry"),
                                                      (False, "retry"), (False, "pass")])
def test_third_visual_failure_follows_layout_verdict(tmp_path, monkeypatch, layout_passed, verdict):
    runtime = _runtime()
    task_path, state_path = _task_state(tmp_path)
    attempt = tmp_path / "covers" / "D1" / "attempt-3.png"
    attempt.parent.mkdir(parents=True)
    Image.new("RGB", (300, 400), "navy").save(attempt, format="PNG")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if layout_passed is not None:
        task = json.loads(task_path.read_text(encoding="utf-8"))
        task["layoutReviewVersion"] = 1
        task_path.write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
        state["productionFingerprint"] = _fingerprint(task)
        monkeypatch.setattr(runtime, "_check_image_review", lambda *_: {
            "passed": layout_passed, "reason": "角部四字未按 2×2 排列", "taskId": "cover-visual-review",
        })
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
        task_path, state_path, 1, verdict, "手部仍有轻微异常", warnings=[])

    if layout_passed is False:
        assert result["status"] == result["finalDecision"] == "layout_review_required"
        assert result["attempts"][-1]["visualQa"]["reason"] == "角部四字未按 2×2 排列"
        assert result["attempts"][-1]["visualQa"]["layoutReview"]["taskId"] == "cover-visual-review"
        assert not (attempt.parent / "master.png").exists()
        assert not list(attempt.parent.glob("*.JPG"))
        assert attempt.is_file()
        assert runtime.record_qa(task_path, state_path, 1, "pass", "重复处理") == result
        assert runtime.generate_one(task_path, state_path, 1) == result
        return

    assert result["finalDecision"] == "accepted_after_max_attempts"
    assert (tmp_path / "covers" / "D1" / "master.png").is_file()
    assert (tmp_path / "covers" / "D1" / "测试标题+IMG_0001.JPG").is_file()
    qa = json.loads(
        (tmp_path / "covers" / "D1" / "visual-qa.json").read_text(encoding="utf-8"))
    assert qa["decision"] == "accepted_after_max_attempts"
    assert "手部仍有轻微异常" in qa["warnings"]


def test_sync_download_timeout_recovers_saved_response(tmp_path,monkeypatch):
    runtime=_runtime();task_path,state_path=_task_state(tmp_path)
    monkeypatch.setattr(runtime,'_settings',lambda:('key','https://api.test','model'))
    submissions=[]
    class Response:
        def raise_for_status(self):pass
        def json(self):return {'data':[{'b64_json':_png_base64()}]}
    monkeypatch.setattr(runtime.requests,'post',lambda *a,**k:submissions.append(True) or Response())
    real_download=runtime._download;downloads=[]
    def download(*args):
        downloads.append(True)
        if len(downloads)==1:raise runtime.requests.Timeout('download timed out')
        return real_download(*args)
    monkeypatch.setattr(runtime,'_download',download)
    with pytest.raises(runtime.requests.Timeout):runtime.generate_one(task_path,state_path,1)
    assert json.loads(state_path.read_text(encoding='utf-8'))['items'][0]['status']=='awaiting_download'
    assert runtime.generate_one(task_path,state_path,1)['status']=='awaiting_visual_qa'
    assert len(submissions)==1


def test_unknown_submission_is_not_automatically_repeated(tmp_path,monkeypatch):
    runtime=_runtime();task_path,state_path=_task_state(tmp_path)
    monkeypatch.setattr(runtime,'_settings',lambda:('key','https://api.test','model'))
    submissions=[]
    def post(*args,**kwargs):
        submissions.append(True);raise runtime.requests.Timeout('response lost')
    monkeypatch.setattr(runtime.requests,'post',post)
    with pytest.raises(runtime.requests.Timeout):runtime.generate_one(task_path,state_path,1)
    with pytest.raises(runtime.CoverRuntimeError,match='non-runnable technical state'):
        runtime.generate_one(task_path,state_path,1)
    assert len(submissions)==1
    state=json.loads(state_path.read_text(encoding='utf-8'))
    assert state['items'][0]['attempts'][0]['status']=='submission_unknown'


def test_failed_pass_records_layout_rejection_before_returning_error(tmp_path,monkeypatch):
    runtime=_runtime();task_path,state_path=_task_state(tmp_path)
    task=json.loads(task_path.read_text(encoding='utf-8'));task['layoutReviewVersion']=1
    task_path.write_text(json.dumps(task),encoding='utf-8')
    state=json.loads(state_path.read_text(encoding='utf-8'));state['productionFingerprint']=_fingerprint(task)
    state['items'][0].update(status='awaiting_visual_qa',attempts=[{'attempt':1,'status':'awaiting_visual_qa'}])
    state_path.write_text(json.dumps(state),encoding='utf-8')
    rejection={'passed':False,'reason':'current actual image violates layout','taskId':'test-review'}
    monkeypatch.setattr(runtime,'_check_image_review',lambda *_:rejection)
    with pytest.raises(runtime.CoverRuntimeError,match='独立成图审核未通过'):
        runtime.record_qa(task_path,state_path,1,'pass','controller inspection')
    progress=json.loads(state_path.read_text(encoding='utf-8'))['items'][0]
    assert progress['qaStatus']=='rejected_requires_revision'
    assert progress['attempts'][0]['latestLayoutReview']==rejection
    assert not progress.get('finalDecision')


def test_source_crop_requires_inspected_preview_and_keeps_original(tmp_path):
    runtime=_runtime();task_path,state_path=_task_state(tmp_path)
    source=tmp_path/'source.jpg';before=source.read_bytes()
    state=json.loads(state_path.read_text(encoding='utf-8'))
    state['items'][0].update(status='pending',attempts=[{'attempt':1,'status':'visual_rejected'}])
    state_path.write_text(json.dumps(state),encoding='utf-8')
    box=[.1,.05,.9,.65]
    preview=runtime.set_reference_crop(task_path,state_path,1,box)
    assert not json.loads(state_path.read_text(encoding='utf-8'))['items'][0].get('referenceCrop')
    with pytest.raises(runtime.CoverRuntimeError,match='必须先实际检查'):
        runtime.set_reference_crop(task_path,state_path,1,box,'reviewer','wrong')
    approved=runtime.set_reference_crop(task_path,state_path,1,box,'reviewer',preview['previewSha256'])
    assert approved['referenceCrop']['sourceSha256']==hashlib.sha256(before).hexdigest()
    assert source.read_bytes()==before


def test_source_crop_rejects_outside_or_empty_boxes(tmp_path):
    runtime=_runtime();source=tmp_path/'source.jpg';Image.new('RGB',(300,400),'white').save(source)
    for crop in ([-.1,0,.8,.8],[0,0,1.1,1],[.5,0,.5,1],[0,.8,1,.2]):
        with pytest.raises(runtime.CoverRuntimeError,match='裁切框'):
            runtime._prep_image(source,tmp_path/'preview.jpg',crop)
