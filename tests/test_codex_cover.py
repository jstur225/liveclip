import json
from pathlib import Path
import uuid

from PIL import Image
import pytest

from pipeline import codex_cover as cover, codex_image, config, workflow
from pipeline.core.utils import read_json, write_json
from pipeline.xingzuo_cover import _image_runtime, _sha256


def test_backend_check_and_no_fallback(monkeypatch):
    monkeypatch.setattr(config, "COVER_IMAGE_BACKEND", "codex")
    monkeypatch.setattr(config, "FLUXPORT_API_KEY", "")
    monkeypatch.setattr(codex_image, "check_login", lambda: "codex")
    assert workflow._cover_backend_check()["ok"]
    monkeypatch.setattr(config, "COVER_IMAGE_BACKEND", "typo")
    assert not workflow._cover_backend_check()["ok"]
    with pytest.raises(RuntimeError, match="COVER_IMAGE_BACKEND"):
        _image_runtime({})


def test_cli_uses_attachments_and_own_thread_only(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("FLUXPORT_API_KEY", "dummy")
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    inputs = [tmp_path / "人像.jpg", tmp_path / "辅助.jpg"]
    events = tmp_path / "log.jsonl"
    thread = str(uuid.uuid4())
    folder = tmp_path / "generated_images" / thread
    folder.mkdir(parents=True)
    image = folder / "result.png"
    image.touch()

    def execute(cmd, **kwargs):
        assert [cmd[i + 1] for i, flag in enumerate(cmd) if flag == "-i"] == list(map(str, inputs))
        assert "read-only" in cmd and "image_generation" in cmd
        assert not {"FLUXPORT_API_KEY", "OPENAI_API_KEY"} & kwargs["env"].keys()
        assert kwargs["input"].decode().endswith("封面")
        for event in ({"type": "thread.started", "thread_id": thread}, {"type": "turn.completed"}):
            kwargs["stdout"].write((json.dumps(event) + "\n").encode())
        return codex_image.subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(codex_image.subprocess, "run", execute)
    assert codex_image.generate("codex", "封面", inputs, events) == (image, thread)
    (folder / "another.png").touch()
    with pytest.raises(RuntimeError, match="唯一 PNG"):
        codex_image.recover(events)
    events.write_text(json.dumps({"type": "thread.started", "thread_id": "../escape"}))
    with pytest.raises(ValueError):
        codex_image.recover(events)


@pytest.fixture
def task_files(tmp_path, monkeypatch):
    if not config.XINGZUO_COVER_SKILL_DIR or not config.XINGZUO_COVER_SKILL_DIR.is_dir():
        pytest.skip("external xingzuo-cover runtime is not installed")
    from test_xingzuo_cover_runtime import _task_state
    rt = cover._runtime()
    task_path, state_path = _task_state(tmp_path)
    task, state = read_json(task_path), read_json(state_path)
    task.update(imageBackend="codex", layoutReviewVersion=cover.review.VERSION)
    item = task["items"][0]
    item.update(sourcePhotoSha256=_sha256(Path(item["sourcePhoto"])),
                mainTitle="知识服务", subtitle="学习方法", informationCards=[],
                layoutSpec={"name": "四角大字", "cardCount": [0, 0],
                            "titleArea": "four-corners", "geometry": "上下各两字"},
                prompt="知识服务，学习方法。" + item["prompt"])
    state["productionFingerprint"] = rt._fingerprint(task)
    write_json(task_path, task)
    write_json(state_path, state)
    monkeypatch.setattr(rt, "_settings", lambda: pytest.fail("unexpected API access"))
    monkeypatch.setattr(cover.review, "review_prompt", lambda *a: {"passed": True})
    return rt, task_path, state_path


def test_chat_binding_validation_and_qa(task_files, tmp_path, monkeypatch):
    rt, task, state = task_files
    req = cover.run_one(*task_files, 1, "prepare")
    assert cover.run_one(*task_files, 1, "prepare") == req
    assert Path(req["referenced_image_paths"][0]).is_file()
    image = tmp_path / "result.png"
    Image.new("RGB", (300, 300)).save(image)
    with pytest.raises(ValueError, match="编号"):
        cover.run_one(*task_files, 1, "import", request_id="old", image=image)
    with pytest.raises(RuntimeError, match="3:4"):
        cover.run_one(*task_files, 1, "import", request_id=req["requestId"], image=image)
    assert not (tmp_path / "covers/D1/attempt-1.png").exists()
    Image.new("RGB", (300, 400)).save(image)
    result = cover.run_one(*task_files, 1, "import", request_id=req["requestId"], image=image)
    assert result["status"] == "awaiting_visual_qa"
    assert cover.run_one(*task_files, 1)["attempts"][0]["outputSha256"] == _sha256(image)
    monkeypatch.setattr(rt, "_check_image_review", lambda *a: {"passed": True})
    assert rt.record_qa(task, state, 1, "pass", "文字与身份通过")["finalDecision"] == "passed"
    assert (tmp_path / "covers/D1/master.png").read_bytes() == image.read_bytes()


def test_timeout_recovers_without_resubmission(task_files, tmp_path, monkeypatch):
    calls = []
    def timeout(*args):
        calls.append(args)
        raise RuntimeError("timeout")
    monkeypatch.setattr(codex_image, "check_login", lambda: "codex")
    monkeypatch.setattr(codex_image, "generate", timeout)
    with pytest.raises(RuntimeError, match="timeout"):
        cover.run_one(*task_files, 1)
    image = tmp_path / "recovered.png"
    Image.new("RGB", (300, 400)).save(image)
    monkeypatch.setattr(codex_image, "recover", lambda path: (image, "original"))
    attempt, = cover.run_one(*task_files, 1)["attempts"]
    assert len(calls) == 1
    assert attempt["codexThreadId"] == "original"
    assert attempt["status"] == "awaiting_visual_qa"
