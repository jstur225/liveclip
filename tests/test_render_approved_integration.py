from concurrent.futures import ThreadPoolExecutor
import json
import shutil
import subprocess

import pytest

from pipeline.config import FFMPEG_BIN, FFPROBE_BIN, NODE_EXE, ROOT
from pipeline.render import _probe_rendered_output, apply_render_policy, render_clip
from pipeline.subtitle_reader import SubtitleReadbackError, compile_approved_plan


def _words(text, start, end):
    width = (end - start) / len(text)
    return [{
        "text": char,
        "start_time": round(start + index * width),
        "end_time": round(start + (index + 1) * width),
    } for index, char in enumerate(text)]


def test_newcut_rejects_corrupt_average_frame_rate_metadata():
    if not shutil.which(str(NODE_EXE)) and not __import__("pathlib").Path(NODE_EXE).exists():
        pytest.skip("Node.js 未安装")
    module_url = (ROOT / "scripts" / "runtime" / "cli" /
                  "render-semantic-plan.mjs").as_uri()
    script = f"""
      import {{ selectVideoFrameRate }} from {json.dumps(module_url)};
      const result = selectVideoFrameRate({{
        avg_frame_rate: "171640463/803060087",
        r_frame_rate: "30/1",
      }});
      console.log(JSON.stringify(result));
    """
    result = json.loads(subprocess.check_output([
        str(NODE_EXE), "--input-type=module", "--eval", script,
    ], text=True))
    assert result["fps"] == 30
    assert result["source"] == "r_frame_rate_fallback"
    assert result["average"] == pytest.approx(0.213733)


def test_newcut_preserves_normal_average_frame_rate():
    if not shutil.which(str(NODE_EXE)) and not __import__("pathlib").Path(NODE_EXE).exists():
        pytest.skip("Node.js 未安装")
    module_url = (ROOT / "scripts" / "runtime" / "cli" /
                  "render-semantic-plan.mjs").as_uri()
    script = f"""
      import {{ selectVideoFrameRate }} from {json.dumps(module_url)};
      console.log(JSON.stringify(selectVideoFrameRate({{
        avg_frame_rate: "24000/1001",
        r_frame_rate: "24/1",
      }})));
    """
    result = json.loads(subprocess.check_output([
        str(NODE_EXE), "--input-type=module", "--eval", script,
    ], text=True))
    assert result["fps"] == pytest.approx(23.976024)
    assert result["source"] == "avg_frame_rate"


def test_newcut_maps_global_clip_to_one_concat_segment():
    if not shutil.which(str(NODE_EXE)) and not __import__("pathlib").Path(NODE_EXE).exists():
        pytest.skip("Node.js 未安装")
    module_url = (ROOT / "scripts" / "runtime" / "cli" /
                  "render-semantic-plan.mjs").as_uri()
    script = f"""
      import {{ selectConcatSegment }} from {json.dumps(module_url)};
      const segments = [
        {{ index: 1, timelineStartMs: 0, timelineEndMs: 1000 }},
        {{ index: 2, timelineStartMs: 1000, timelineEndMs: 2500 }},
      ];
      console.log(JSON.stringify({{
        inside: selectConcatSegment(segments, 1200, 2200)?.index,
        crossing: selectConcatSegment(segments, 900, 1200),
      }}));
    """
    result = json.loads(subprocess.check_output([
        str(NODE_EXE), "--input-type=module", "--eval", script,
    ], text=True))
    assert result == {"inside": 2, "crossing": None}


@pytest.mark.skipif(not FFMPEG_BIN.exists() or not FFPROBE_BIN.exists(),
                    reason="项目 ffmpeg 未安装")
def test_render_output_gate_rejects_slide_show_frame_rate(tmp_path):
    video = tmp_path / "low-fps.mp4"
    subprocess.run([
        str(FFMPEG_BIN), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=1080x1920:r=1:d=2.2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2.2",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(video),
    ], check=True)
    with pytest.raises(RuntimeError, match="成片帧率异常"):
        _probe_rendered_output(video)


@pytest.mark.skipif(not FFMPEG_BIN.exists() or not FFPROBE_BIN.exists(),
                    reason="项目 ffmpeg 未安装")
def test_newcut_renders_approved_text_and_removes_deleted_media(tmp_path):
    if not shutil.which(str(NODE_EXE)) and not __import__("pathlib").Path(NODE_EXE).exists():
        pytest.skip("Node.js 未安装")

    video = tmp_path / "source.mp4"
    subprocess.run([
        str(FFMPEG_BIN), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=320x240:r=24:d=4.2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4.2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-shortest", str(video),
    ], check=True)

    rows = []
    for start, end, text in [
        (0, 900, "第一句"),
        (1000, 1900, "删除这句"),
        (2000, 2900, "第三句"),
        (3000, 3900, "最后一句需要删除后半段"),
    ]:
        rows.append({
            "start_time": start, "end_time": end, "text": text,
            "words": _words(text, start, end),
        })
    transcript = tmp_path / "semantic-source.json"
    transcript.write_text(json.dumps({"result": {"utterances": rows}}, ensure_ascii=False),
                          encoding="utf-8")
    base_plan = [{
        "index": 1,
        "title": "集成测试",
        "titleLines": ["集成测试"],
        "account": ["商学院商业号"],
        "startUtteranceIndex": 0,
        "endUtteranceIndex": 3,
        "hook": {
            "startUtteranceIndex": 0,
            "endUtteranceIndex": 0,
            "reason": "测试正文前5秒高光不得重复",
        },
        "keywords": [],
    }]
    feishu_rows = [{
        "index": 1,
        "recordId": "rec-1",
        "title": "D1｜集成测试",
        "shortTitle": "集成测试",
        "videoDescription": "集成测试\n#人工终稿",
        "account": ["商学院商业号"],
        "status": "选中",
        "highlightContent": "运用视频本身前5秒",
        "content": "\n".join([
            "[00:00:00] 人工第一句",
            "[00:00:02] 第三句",
            "[00:00:03] 最后一句",
        ]),
    }]
    plan, report = compile_approved_plan("integration", feishu_rows, base_plan, rows)
    plan[0]["titleLines"] = ["集成测试"]
    plan[0]["titleHighlightPhrase"] = "集成"
    assert report["summary"]["textCorrectionUtterances"] == 1
    assert report["summary"]["partialDeletionRanges"] == 1
    assert report["summary"]["deletedUtterances"] == 1
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "out"

    render_clip(str(video), str(transcript), str(plan_path), str(output))

    videos = list(output.glob("01_*.mp4"))
    assert len(videos) == 1
    resolved = json.loads((output / "edit-plans.json").read_text(encoding="utf-8"))[0]
    assert resolved["cleanup"]["totalRemovedMs"] > 900
    assert resolved["hook"] is None
    assert resolved["hookAudit"]["status"] == "none"
    assert resolved["hookAudit"]["reason"] == "选题未提供高光片段"
    assert resolved["layoutAudit"]["status"] == "passed"
    assert resolved["layoutAudit"]["subtitles"]["maxLines"] == 1
    assert resolved["layoutAudit"]["subtitles"]["overflowEvents"] == 0
    assert any(caption["text"] == "人工第一句" for caption in resolved["captions"])
    assert all("删除这句" not in caption["text"] for caption in resolved["captions"])
    assert max(caption["endMs"] for caption in resolved["captions"]) <= (
        resolved["editPlan"]["outputDurationMs"])
    duration = float(subprocess.check_output([
        str(FFPROBE_BIN), "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(videos[0]),
    ], text=True).strip())
    assert 2.0 <= duration < 3.0


@pytest.mark.skipif(not FFMPEG_BIN.exists() or not FFPROBE_BIN.exists(),
                    reason="项目 ffmpeg 未安装")
def test_whole_source_render_keeps_head_tail_and_internal_pauses(tmp_path):
    if not shutil.which(str(NODE_EXE)) and not __import__("pathlib").Path(NODE_EXE).exists():
        pytest.skip("Node.js 未安装")
    video = tmp_path / "whole-source.mp4"
    subprocess.run([
        str(FFMPEG_BIN), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=320x240:r=25:d=4.2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4.2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-shortest", str(video),
    ], check=True)
    rows = [{
        "start_time": start, "end_time": end, "text": text,
        "words": _words(text, start, end),
    } for start, end, text in [(500, 900, "第一句"), (2850, 3450, "第二句")]]
    base_plan = [{
        "index": 1, "title": "整片测试", "titleLines": ["整片测试"],
        "startUtteranceIndex": 0, "endUtteranceIndex": 1, "hook": None,
    }]
    approved_row = {
        "index": 1, "recordId": "rec-whole-source", "title": "D1｜整片测试",
        "shortTitle": "整片测试", "videoDescription": "整片测试\n#测试",
        "account": ["商学院商业号"], "status": "选中",
        "highlightContent": "运用视频本身前5秒",
        "content": "[00:00:00] 第一句\n[00:00:02] 第二句",
    }
    with pytest.raises(SubtitleReadbackError, match="完整口播须保留"):
        compile_approved_plan(
            "integration", [{**approved_row, "content": "[00:00:00] 第一句"}],
            base_plan, rows, whole_source_duration_ms=4200)
    approved, report = compile_approved_plan(
        "integration", [approved_row], base_plan, rows, whole_source_duration_ms=4200)
    approved[0]["titleHighlightPhrase"] = "整片"
    plan = apply_render_policy(approved, speech_activity={
        "noSpeechRanges": [{"startMs": 1000, "endMs": 2800, "durationMs": 1800}],
        "speechSegments": [{"startMs": 500, "endMs": 900}, {"startMs": 2850, "endMs": 3450}],
    })
    assert report["items"][0]["expectedDurationMs"] == 4200
    assert plan[0]["cleanup"]["noSpeechDetection"]["removeAudioAndVideo"] is False
    transcript = tmp_path / "semantic-source.json"
    transcript.write_text(json.dumps({"result": {"utterances": rows}}), encoding="utf-8")
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    output = tmp_path / "out"
    other_plan = tmp_path / "other-plan.json"
    other_title = "原片十二月运程"
    other_plan.write_text(json.dumps([{
        **plan[0], "title": other_title, "titleLines": [other_title],
        "titleHighlightPhrase": "运程",
    }]), encoding="utf-8")
    other_output = tmp_path / "other-out"
    with ThreadPoolExecutor(max_workers=2) as pool:
        renders = [
            pool.submit(render_clip, str(video), str(transcript), str(path), str(target))
            for path, target in ((plan_path, output), (other_plan, other_output))
        ]
        for result in renders:
            result.result()
    resolved = json.loads((output / "edit-plans.json").read_text(encoding="utf-8"))[0]
    other = json.loads((other_output / "edit-plans.json").read_text(encoding="utf-8"))[0]
    assert other["titleLayout"]["lines"][0]["measureFile"] != resolved["titleLayout"]["lines"][0]["measureFile"]
    assert resolved["cleanup"]["totalRemovedMs"] == 0
    assert resolved["hook"] is None
    assert resolved["editPlan"]["outputDurationMs"] == 4200
    segment, = resolved["editPlan"]["timeline"]
    assert (segment["sourceStartMs"], segment["sourceEndMs"]) == (0, 4200)
    rendered, = output.glob("*.mp4")
    duration = float(subprocess.check_output([
        str(FFPROBE_BIN), "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(rendered),
    ], text=True).strip())
    assert duration == pytest.approx(4.2, abs=0.05)


@pytest.mark.skipif(not FFMPEG_BIN.exists() or not FFPROBE_BIN.exists(),
                    reason="项目 ffmpeg 未安装")
def test_selected_highlight_is_kept_when_cleanup_moves_it_inside_first_five_seconds(tmp_path):
    if not shutil.which(str(NODE_EXE)) and not __import__("pathlib").Path(NODE_EXE).exists():
        pytest.skip("Node.js 未安装")

    video = tmp_path / "source.mp4"
    subprocess.run([
        str(FFMPEG_BIN), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=320x240:r=24:d=9.2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=9.2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-shortest", str(video),
    ], check=True)

    rows = []
    for start, end, text in [
        (0, 1000, "正文开头"),
        (6000, 7000, "飞书选中的高光"),
        (7500, 8500, "正文结尾"),
    ]:
        rows.append({
            "start_time": start, "end_time": end, "text": text,
            "words": _words(text, start, end),
        })
    transcript = tmp_path / "semantic-source.json"
    transcript.write_text(json.dumps({"result": {"utterances": rows}}, ensure_ascii=False),
                          encoding="utf-8")
    base_plan = [{
        "index": 1,
        "title": "高光保留测试",
        "titleLines": ["高光保留测试"],
        "account": ["商学院商业号"],
        "startUtteranceIndex": 0,
        "endUtteranceIndex": 2,
        "hook": None,
        "keywords": [],
    }]
    feishu_rows = [{
        "index": 1,
        "recordId": "rec-1",
        "title": "D1｜高光保留测试",
        "shortTitle": "高光保留",
        "videoDescription": "高光保留测试\n#人工终稿",
        "account": ["商学院商业号"],
        "status": "选中",
        "highlightContent": "[00:00:06] 飞书选中的高光",
        "content": "\n".join([
            "[00:00:00] 正文开头",
            "[00:00:06] 飞书选中的高光",
            "[00:00:07] 正文结尾",
        ]),
    }]
    plan, _report = compile_approved_plan(
        "integration-highlight", feishu_rows, base_plan, rows)
    plan[0]["titleLines"] = ["高光保留测试"]
    plan[0]["titleHighlightPhrase"] = "高光"
    plan[0]["cleanup"].update({
        "autoDetect": False,
        "removeSourceRangesMs": [{
            "startMs": 1000,
            "endMs": 3500,
            "reason": "测试清理正文开头后的停顿",
        }],
    })
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "out"

    render_clip(str(video), str(transcript), str(plan_path), str(output))

    resolved = json.loads((output / "edit-plans.json").read_text(encoding="utf-8"))[0]
    assert resolved["hookAudit"]["status"] == "selected"
    assert resolved["hookAudit"]["cleanedBodyOffsetMs"] == 3500
    assert resolved["hook"]["text"] == "飞书选中的高光"
