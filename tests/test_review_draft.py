import json
import subprocess
from pathlib import Path

import pytest

from pipeline import review_draft as d
from pipeline.core.utils import read_json, write_json
from pipeline.config import NODE_EXE, ROOT
from pipeline.topics_local import NO_HIGHLIGHT_MARKER


def record(index=1, verdict="通过", status="待选"):
    return {"record_id": f"rec{index}", "fields": {"序号": index, "批次": "batch", "标题": "D1｜客户选择",
        "内容": "[00:00:00] 客户需要什么？\n[00:00:03] 先问清楚再介绍。", "U编号区间": "U0000 - U0001",
        "适用账号": "商学院商业号", "高光片段": NO_HIGHLIGHT_MARKER, "AI审核结论": verdict, "状态": status}}


@pytest.mark.parametrize("version, strong_count, decision", [
    (3, 0, "pass"), (4, 0, "reject"), (4, 1, "reject"), (4, 2, "pass"), (4, 5, "pass"),
])
def test_independent_draft_review_uses_versioned_strong_threshold(tmp_path, version, strong_count, decision):
    from pipeline.topic_review import CORE_DIMENSIONS

    body = [{"index": 0, "text": "先问清楚客户需求"}]
    evidence = [{"index": 0, "quote": "客户需求"}]
    item = {"batchId": "batch", "candidateId": "candidate", "topicIndex": 1,
            "complete": True, "faithful": True, "takeaway": "明确客户需求", "reason": "根据正文判断",
            "evidence": evidence, "decision": decision,
            "dimensions": {key: {"level": "strong" if index < strong_count else "medium",
                                 "reason": "正文支持此项", "evidence": evidence}
                           for index, key in enumerate(CORE_DIMENSIONS)}}
    metadata = {"reviewRulesVersion": version, "rulesSha256": "frozen-rules"}
    write_json(tmp_path / "blind-input.json", {**metadata, "candidates": [
        {"candidateId": "candidate", "body": body}]})
    report = {**metadata, "items": [item]}
    write_json(tmp_path / "final-review.json", report)
    selected, _ = d.review_passes("batch", tmp_path)
    assert selected == ({1: body} if decision == "pass" else {})
    if decision == "reject":
        item["decision"] = "pass"
        write_json(tmp_path / "final-review.json", report)
        with pytest.raises(d.ReviewDraftError, match="终审门槛与结论不一致"):
            d.review_passes("batch", tmp_path)


def test_ai_draft_compile_does_not_create_human_approval():
    source = [{"start_time": 0, "end_time": 2000, "text": "客户需要什么？"},
              {"start_time": 3000, "end_time": 6000, "text": "先问清楚再介绍。"}]
    plan = d.compile_plan(d.view(record()), source, {})
    assert plan["reviewDraft"]["humanSubtitlesApproved"] is False
    assert "approvedSubtitles" not in plan
    assert [x["text"] for x in plan["draftSubtitles"]] == [x["text"] for x in source]
    assert plan["cleanup"]["enabled"] is False


def test_v2_publication_guard_stops_attachment_after_upload_if_paused(tmp_path, monkeypatch):
    from pipeline import review_draft_sticker as stickers
    row = {'recordId': 'r1', 'index': 1}
    plan = {'index': 1, 'recordId': 'r1', 'subtitles': {},
            'reviewDraft': {'wholeSentenceCleanup': {'entryFingerprint': 'cleanup'}}}
    monkeypatch.setattr(d, 'job_dir', lambda *a: tmp_path)
    monkeypatch.setattr(d, 'read_manifest', lambda *a: {'sourcePath': 'source.mp4'})
    monkeypatch.setattr(d, 'inventory', lambda *a: ([row], 'review'))
    monkeypatch.setattr(d, 'source_identity', lambda *a: {'source': 'immutable'})
    monkeypatch.setattr(d, 'compile_cleaned_plans', lambda *a: [plan])
    monkeypatch.setattr(d, 'fingerprint', lambda *a: 'cache-key')
    monkeypatch.setattr(d.f, '_target', lambda *a: ('base', 'table', {}))
    monkeypatch.setattr(d.f, '_selection_fields', lambda *a: [{'field_name': '审核草稿', 'type': 17}])
    monkeypatch.setattr(stickers, 'load', lambda *a: {1: {'placementMode': 'disabled',
        'disableAuthorization': {}, 'evidenceFingerprint': 'evidence', 'subtitleMarginV': 320,
        'subtitleBand': 'standard'}})
    write_json(tmp_path / 'semantic-source.json', {'result': {'utterances': []}})
    media = {'sha256': 'same-encoded-bytes'}
    write_json(tmp_path / 'review-drafts/D1-cache-key/render-receipt.json',
               {'videoFile': str(tmp_path / 'cached.mp4'), 'media': media})
    monkeypatch.setattr(d, 'probe', lambda *a: media)
    uploads = []
    monkeypatch.setattr(d, 'upload_media', lambda *a: uploads.append('uploaded') or 'token')
    monkeypatch.setattr(d, 'attach', lambda *a: pytest.fail('paused job must not attach'))
    checks = []
    def guard():
        checks.append(len(checks))
        if len(checks) == 3:
            raise d.ReviewDraftError('paused before attachment')
    with pytest.raises(d.ReviewDraftError, match='paused'):
        d._run('batch', publish=True, publication_guard=guard)
    assert uploads == ['uploaded'] and len(checks) == 3


@pytest.mark.parametrize("change", [None, "edited_body", "bad_word_times", "other_record"])
def test_draft_compiles_audited_phrase_hook_without_weakening_source_checks(tmp_path, monkeypatch, change):
    text = "原话高光。后面还有解释。"
    source = [{"start_time": 0, "end_time": 2000, "text": "客户需要什么？"},
              {"start_time": 8000, "end_time": 8000 + len(text) * 500, "text": text,
               "words": [{"text": char, "start_time": 8000 + i * 500,
                          "end_time": 8500 + i * 500} for i, char in enumerate(text)]}]
    row = d.view(record())
    row["content"] = "[00:00:00] 客户需要什么？\n[00:00:08] " + text
    row["highlightContent"] = "[00:00:08] 原话高光。"
    candidate = {"index": 1, "recordId": "other" if change == "other_record" else "rec1",
                 "hook": {"startUtteranceIndex": 1, "endUtteranceIndex": 1, "quote": "原话高光。"}}
    write_json(tmp_path / "semantic-plan.json", [candidate])
    monkeypatch.setattr(d, "job_dir", lambda _: tmp_path)
    if change == "edited_body":
        row["content"] = row["content"].replace("后面还有解释", "人工改了后半句")
    elif change == "bad_word_times":
        source[1]["words"][0]["text"] = "错"
    if change is not None:
        from pipeline.subtitle_reader import SubtitleReadbackError
        with pytest.raises(SubtitleReadbackError):
            d.compile_plan(row, source, {"batchId": "batch"})
        return
    plan = d.compile_plan(row, source, {"batchId": "batch"})
    assert plan["hook"]["quote"] == "原话高光。"
    assert (plan["hook"]["sourceStartMs"], plan["hook"]["sourceEndMs"]) == (8000, 10000)
    assert plan["hook"]["sourceEndMs"] < source[1]["end_time"]
    assert plan["reviewDraft"]["humanSubtitlesApproved"] is False


def test_draft_inventory_excludes_rejected_and_human_discarded(monkeypatch):
    monkeypatch.setattr(d, "review_passes", lambda *a: ({1: None, 2: None, 3: None}, "review"))
    monkeypatch.setattr(d, "fetch_records", lambda *a: [record(), record(2, verdict="淘汰"), record(3, status="弃选")])
    rows, _ = d.inventory("batch")
    assert [x["recordId"] for x in rows] == ["rec1"]
    with pytest.raises(d.ReviewDraftError, match="AI通过"):
        d.inventory("batch", record_ids=["rec3"])


def test_draft_attachment_appends_without_touching_content(tmp_path, monkeypatch):
    rec = record()
    rec["fields"]["审核草稿"] = [{"file_token": "older", "name": "older.mp4"}]
    expected = d.view(rec)
    writes = []
    monkeypatch.setattr(d.f, "_target", lambda *a: ("base", "table", {}))

    def api(method, path, body=None):
        if method == "PUT":
            writes.append(body)
            rec["fields"].update(body["fields"])
        return {"record": rec}

    monkeypatch.setattr(d.f, "_api", api)
    d.attach("batch", expected, "new", "审核草稿", tmp_path / "state.json")
    assert writes == [{"fields": {"审核草稿": [{"file_token": "older"}, {"file_token": "new"}]}}]
    assert d.view(rec) == expected
    d.attach("batch", expected, "new", "审核草稿", tmp_path / "state.json")
    assert len(writes) == 1


@pytest.mark.parametrize("changed_field", ["内容", "草稿字幕", "批次", "IP老师"])
def test_content_change_during_render_prevents_attachment(tmp_path, monkeypatch, changed_field):
    original = record()
    expected = d.view(original)
    original["fields"][changed_field] = "teacher edited content or routing"
    monkeypatch.setattr(d.f, "_target", lambda *a: ("base", "table", {}))
    monkeypatch.setattr(d.f, "_api", lambda *a, **k: {"record": original})
    with pytest.raises(d.ReviewDraftError, match="记录已变更"):
        d.attach("batch", expected, "new", "审核草稿", tmp_path / "state.json")
    assert not (tmp_path / "state.json").exists()


def test_large_draft_upload_preserves_part_order_and_recovers_token(tmp_path, monkeypatch):
    path = tmp_path / "draft.mp4"
    path.write_bytes(b"x" * (21 * 1024 * 1024))
    calls = []

    def api(method, endpoint, body):
        calls.append(endpoint)
        if endpoint.endswith("upload_prepare"):
            assert body["parent_type"] == "bitable_file"
            return {"upload_id": "upload", "block_num": 3, "block_size": 8 * 1024 * 1024}
        assert body == {"upload_id": "upload", "block_num": 3}
        return {"file_token": "uploaded"}

    parts = []
    monkeypatch.setattr(d.f, "_api", api)
    monkeypatch.setattr(d, "multipart", lambda endpoint, fields, data, name: parts.append((fields["seq"], len(data))) or {})
    state = tmp_path / "upload.json"
    assert d.upload_media(path, "base", state) == "uploaded"
    assert parts == [(0, 8 * 1024 * 1024), (1, 8 * 1024 * 1024), (2, 5 * 1024 * 1024)]
    assert d.upload_media(path, "base", state) == "uploaded"
    assert len(calls) == 2 and len(parts) == 3


def test_unknown_upload_finish_cannot_start_a_second_upload(tmp_path, monkeypatch):
    path = tmp_path / "draft.mp4"
    path.write_bytes(b"small")
    import hashlib
    state = tmp_path / "upload.json"
    write_json(state, {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "uploadId": "first", "finishAttempted": True})
    monkeypatch.setattr(d.f, "_api", lambda *a: pytest.fail("must not replay upload"))
    with pytest.raises(d.ReviewDraftError, match="结果未知"):
        d.upload_media(path, "base", state)


def test_renderer_has_separate_720_draft_gate_and_1080_default():
    url = (ROOT / "scripts/runtime/cli/render-semantic-plan.mjs").as_uri()
    script = f"""
    import {{ deliveryCanvasForVideo, validateReviewDraftPlan }} from {json.dumps(url)};
    const clip = {{ index:1, title:'test', titleLines:['test'], startUtteranceIndex:0,endUtteranceIndex:0,
      reviewDraft:{{humanSubtitlesApproved:false}}, draftSubtitles:[{{utteranceIndex:0,sourceStartMs:0,sourceEndMs:1000,text:'test'}}] }};
    validateReviewDraftPlan([clip], '720p');
    let blocked=false;try {{validateReviewDraftPlan([clip],undefined)}}catch{{blocked=true}}
    console.log(JSON.stringify({{normal:deliveryCanvasForVideo({{width:720,height:1280}}),
      draft:deliveryCanvasForVideo({{width:1920,height:3414,reviewDraftShortSide:720}}),blocked}}));
    """
    result = json.loads(subprocess.check_output([str(NODE_EXE), "--input-type=module", "--eval", script], text=True))
    assert result == {"normal": {"width": 1080, "height": 1920}, "draft": {"width": 720, "height": 1280}, "blocked": True}


def test_draft_lock_rejects_same_batch_concurrent_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(d, "job_dir", lambda *a: tmp_path)
    with d.draft_lock("batch"):
        with pytest.raises(d.ReviewDraftError, match="正在执行"):
            with d.draft_lock("batch"):
                pass
    assert not (tmp_path / ".review-draft.lock").exists()


def test_replacing_own_draft_keeps_unrelated_attachments(tmp_path, monkeypatch):
    rec = record()
    rec["fields"]["审核草稿"] = [{"file_token": "old-draft"}, {"file_token": "manual-other"}]
    monkeypatch.setattr(d.f, "_target", lambda *a: ("base", "table", {}))
    writes = []
    def api(method, path, body=None):
        if method == "PUT":
            writes.append(body)
            rec["fields"].update(body["fields"])
        return {"record": rec}
    monkeypatch.setattr(d.f, "_api", api)
    d.attach("batch", d.view(rec), "new-draft", "审核草稿", tmp_path / "state.json", ["old-draft"])
    assert writes == [{"fields": {"审核草稿": [{"file_token": "manual-other"}, {"file_token": "new-draft"}]}}]
    d.attach("batch", d.view(rec), "new-draft", "审核草稿", tmp_path / "state.json", ["new-draft"])
    assert len(writes) == 1


def test_draft_sticker_cannot_move_original_subtitles():
    from pipeline import review_draft_sticker as draft
    assert draft.subtitle_margin(1280, "standard") == 320
    with pytest.raises(d.ReviewDraftError, match="原standard"):
        draft.subtitle_margin(1280, "review-low")
    # Touching the original band's bottom is allowed, no extra gap required.
    with pytest.raises(d.ReviewDraftError, match="完整位于贴片下方"):
        draft.validate_pair({"y": 960, "height": 235}, 720, 1280, "standard")
    draft.validate_pair({"y": 652, "height": 235}, 720, 1280, "standard")
    with pytest.raises(d.ReviewDraftError):
        draft.validate_pair({"y": 959, "height": 235}, 720, 1280, "standard")
    with pytest.raises(d.ReviewDraftError):
        draft.validate_pair({"y": 653, "height": 235}, 720, 1280, "standard")


@pytest.mark.parametrize("band,margin,y,valid", [
    ("standard", 320, 973, False),
    ("standard", 320, 959, False),
    ("review-low", 154, 973, False),
])
def test_render_contract_locks_subtitles_and_allows_sticker_below(band, margin, y, valid):
    from pipeline import teacher_sticker as sticker
    asset = sticker.resolve_account_asset(["商学院商业号"])
    placement = sticker.choose_static_placement(asset, 720, 1280, "left-middle")
    plan = [{"index": 1, "title": "字幕原位", "titleLines": ["字幕原位"],
        "startUtteranceIndex": 0, "endUtteranceIndex": 0,
        "reviewDraft": {"humanSubtitlesApproved": False},
        "subtitles": {"marginV": margin, "positionBand": band},
        "teacherSticker": {**asset, **placement, "y": y, "reviewLowerLayout": True,
            "canvasWidth": 720, "canvasHeight": 1280, "evidenceFingerprint": "a" * 64,
            "subjectPosition": "center", "faceClearance": "clear", "subtitleBand": band,
            "subtitleFaceClearance": "clear", "subtitleMarginV": margin, "confidence": "high",
            "reason": "固定字幕原位，贴片放下方"}}]
    script = "import {validateSemanticPlan} from './scripts/runtime/packages/newcut-core/src/index.mjs';" + f"validateSemanticPlan({json.dumps(plan, ensure_ascii=False)});"
    result = subprocess.run([str(NODE_EXE), "--input-type=module", "--eval", script], cwd=ROOT,
                            capture_output=True, text=True, encoding="utf-8")
    assert (result.returncode == 0) is valid, result.stderr
    if band != "standard":
        assert "字幕固定带无效" in result.stderr


def test_sticker_frame_mutation_invalidates_review(tmp_path, monkeypatch):
    import hashlib
    from pipeline import review_draft_sticker as s
    from pipeline.isolated_agent import fingerprint
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"original-frame")
    task = {"inputFingerprint": fingerprint([]), "renderLayoutPlanFingerprint": fingerprint([]),
        "sourceIdentity": {"video": "source"}, "policyVersion": s.POLICY_VERSION, "items": [{"frameEvidence": [
            {"path": str(frame), "sha256": hashlib.sha256(frame.read_bytes()).hexdigest()}]}]}
    task["taskFingerprint"] = fingerprint(task)
    monkeypatch.setattr(d, "source_identity", lambda *a: {"video": "source"})
    s.validate_current("batch", task, [], [])
    frame.write_bytes(b"different-frame")
    with pytest.raises(d.ReviewDraftError, match="证据变更"):
        s.validate_current("batch", task, [], [])


def legacy_sticker_asset(account):
    from pipeline import teacher_sticker as t
    asset = t.resolve_account_asset([account])
    path = f"assets/teacher-stickers/{asset['assetId']}.png"
    info = t._png_info(ROOT / path)
    return {**asset, "assetPath": path, "assetSha256": t._file_sha256(ROOT / path),
            "nativeWidth": info['width'], "nativeHeight": info['height']}


@pytest.mark.parametrize("account", ["商学院商业号", "研究院星座号"])
def test_old_style_c_is_rejected_even_with_its_reference_hash(account):
    from pipeline import teacher_sticker as t, review_draft_sticker as s
    asset = legacy_sticker_asset(account)
    width, height, y = (253, 235, 696) if asset["assetId"] == "business" else (260, 230, 685)
    placement = {**asset, "x": 8, "y": y, "width": width, "height": height,
        "placementZone": "left-lower", "anchor": "left-middle", "verticalPlacement": "lower",
        "scalePercent": 100, "approvedStyleId": "user-approved-style-C-20261118",
        "visualPolicyVersion": s.POLICY_VERSION, "canvasWidth": 720, "canvasHeight": 1280,
        "subtitleBand": "standard", "subtitleMarginV": 320}
    assert not s.is_approved_placement(placement, 720, 1280)
    script = "import {matchesApprovedDraftStickerStyle} from './scripts/runtime/packages/newcut-core/src/index.mjs';"
    script += f"console.log(JSON.stringify(matchesApprovedDraftStickerStyle({json.dumps(placement)})));"
    result = subprocess.check_output([str(NODE_EXE), "--input-type=module", "--eval", script], cwd=ROOT, text=True)
    assert json.loads(result) is False


@pytest.mark.parametrize("account", ["商学院商业号", "研究院星座号"])
@pytest.mark.parametrize("mutation,valid", [(None, True), ("assetSha256", False), ("y", False)])
def test_universal_draft_preserves_original_size_and_stays_above_captions(account, mutation, valid):
    from pipeline import teacher_sticker as t, review_draft_sticker as s
    asset = t.resolve_account_asset([account])
    placement = {**asset, **s.approved_placement(asset, 720, 1280),
                 "canvasWidth": 720, "canvasHeight": 1280,
                 "subtitleBand": "standard", "subtitleMarginV": 320, "visualPolicyVersion": s.POLICY_VERSION}
    assert placement['assetSha256'] == t.UNIVERSAL_ASSET_SHA256
    assert placement['y'] + placement['height'] <= 1280 - 320 - round(720 * 110 / 1080)
    s.validate_pair(placement, 720, 1280, 'standard')
    if mutation == 'assetSha256':placement[mutation] = '0' * 64
    elif mutation == 'y':placement[mutation] += 1
    assert s.is_approved_placement(placement, 720, 1280) is valid
    script = "import {matchesApprovedDraftStickerStyle} from './scripts/runtime/packages/newcut-core/src/index.mjs';"
    script += f"console.log(JSON.stringify(matchesApprovedDraftStickerStyle({json.dumps(placement)})));"
    result = subprocess.check_output([str(NODE_EXE), '--input-type=module', '--eval', script], cwd=ROOT, text=True)
    assert json.loads(result) is valid


def test_global_draft_queue_serializes_different_batches(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    monkeypatch.setattr(d, "ROOT", tmp_path)
    entered = Event()
    def next_batch():
        with d.serial_draft_lock("batch-two"):
            entered.set()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with d.serial_draft_lock("batch-one"):
            future = pool.submit(next_batch)
            assert not entered.wait(0.1)
        future.result(timeout=3)
    assert entered.is_set()
    assert not (tmp_path / "workspace/.review-draft-serial.lock").exists()


@pytest.mark.parametrize("record_id", ["reczz28NXJv4kRmw", "reczz28NXJv4kp4X", "unrelated-record"])
def test_old_right_record_exceptions_are_retired(record_id):
    from pipeline import review_draft_sticker as s
    placement = {**legacy_sticker_asset("研究院星座号"), "recordId": record_id,
        "x": 452, "y": 685, "width": 260, "height": 230,
        "placementZone": "right-lower", "anchor": "right-middle", "verticalPlacement": "lower",
        "scalePercent": 100, "approvedStyleId": "user-approved-right-exception-20261118",
        "visualPolicyVersion": s.POLICY_VERSION, "canvasWidth": 720, "canvasHeight": 1280}
    assert not s.is_approved_placement(placement, 720, 1280)
    script = "import {matchesApprovedDraftStickerStyle} from './scripts/runtime/packages/newcut-core/src/index.mjs';"
    script += f"console.log(JSON.stringify(matchesApprovedDraftStickerStyle({json.dumps(placement)})));"
    result = subprocess.check_output([str(NODE_EXE), "--input-type=module", "--eval", script], cwd=ROOT, text=True)
    assert json.loads(result) is False


@pytest.mark.parametrize("zone", ["left-middle", "right-middle"])
@pytest.mark.parametrize("scale", [100, 70])
def test_plan_only_generates_real_ass_without_encoding_video(tmp_path, zone, scale):
    from pipeline import teacher_sticker as t, review_draft_sticker as s
    from pipeline.config import FFMPEG_BIN
    video = tmp_path / "source.mp4"
    subprocess.run([str(FFMPEG_BIN), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
        "color=c=black:s=320x568:r=24:d=6.2", "-f", "lavfi", "-i",
        "sine=frequency=440:sample_rate=44100:duration=6.2", "-c:v", "libx264", "-preset", "ultrafast",
        "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(video)], check=True)
    source = [{"start_time": 0, "end_time": 2000, "text": "客户需要什么？"},
              {"start_time": 3000, "end_time": 6000, "text": "先问清楚再介绍。"}]
    for row in source:
        step = (row["end_time"] - row["start_time"]) / len(row["text"])
        row["words"] = [{"text": char, "start_time": round(row["start_time"] + i*step),
                         "end_time": round(row["start_time"] + (i+1)*step)} for i,char in enumerate(row["text"])]
    long_title = "讲者谈课程价值：设计、带领与陪伴"
    row = record()
    row["fields"]["标题"] = "D1｜" + long_title
    plan = d.compile_plan(d.view(row), source, {},
        title_lines=["讲者谈课程价值：", "设计、带领与陪伴"], highlight_phrase="课程价值")
    asset = t.resolve_account_asset(["商学院商业号"])
    plan["teacherSticker"] = {**asset, **s.approved_placement(asset, 720, 1280, zone, scale_percent=scale), "canvasWidth": 720,
        "canvasHeight": 1280, "evidenceFingerprint": "a" * 64, "subjectPosition": "center", "faceBand": "middle",
        "faceClearance": "clear", "subtitleBand": "standard", "subtitleFaceClearance": "clear", "subtitleMarginV": 320,
        "visualPolicyVersion": s.POLICY_VERSION, "scalePercent": scale, "faceGapPixels": 39,
        "confidence": "high", "reason": "仅生成真实字幕预检文件",
        "leftPlacementRejected": {"faceClearance": "blocked", "reason": "左侧抽帧遮住下巴"}}
    plan["reviewDraft"]["stickerRequired"] = True
    plan["subtitles"].update(marginV=320, positionBand="standard")
    transcript = tmp_path / "source.json"
    plans = tmp_path / "plan.json"
    write_json(transcript, {"result": {"utterances": source}})
    write_json(plans, [plan])
    output = tmp_path / "out"
    subprocess.run([str(NODE_EXE), str(ROOT / "scripts/newcut.mjs"), "render", "--video", str(video),
        "--transcript", str(transcript), "--plan", str(plans), "--output", str(output),
        "--review-draft", "720p", "--plan-only", "true"], cwd=ROOT, check=True, capture_output=True)
    resolved = read_json(output / "edit-plans.json")[0]
    assert resolved["previewOnly"] is True and resolved["videoFile"] is None
    assert not list(output.glob("*.mp4"))
    ass = Path(resolved["subtitleFile"]).read_text(encoding="utf-8")
    assert "客户需要什么" in ass and ",320,1" in ass
    assert len([line for line in ass.splitlines() if line.startswith("Dialogue: 1")]) == 2
    assert resolved["titleLayout"]["lines"][0]["text"] == plan["titleLines"][0]
    if zone == "left-middle" and scale == 100:
        # The exact old V2 bug must fail at the real renderer, even if width
        # measurement is disabled; valid layout above generated two ASS rows.
        broken = {**plan, "titleLines": [long_title],
                  "subtitles": {**plan["subtitles"], "measureTitleWidth": False}}
        write_json(plans, [broken])
        rejected = subprocess.run([str(NODE_EXE), str(ROOT / "scripts/newcut.mjs"), "render",
            "--video", str(video), "--transcript", str(transcript), "--plan", str(plans),
            "--output", str(tmp_path / "rejected-title"), "--review-draft", "720p"],
            cwd=ROOT, capture_output=True)
        assert rejected.returncode != 0 and "必须是2行" in rejected.stderr.decode("utf-8")
        assert not list((tmp_path / "rejected-title").glob("*.mp4"))
    # Exercise the real draft graph with a late hook, then body from time zero.
    plan["hook"] = {"startUtteranceIndex": 1, "endUtteranceIndex": 1, "reason": "晚段原话高光"}
    write_json(plans, [plan])
    rendered = tmp_path / "rendered"
    subprocess.run([str(NODE_EXE), str(ROOT / "scripts/newcut.mjs"), "render", "--video", str(video),
        "--transcript", str(transcript), "--plan", str(plans), "--output", str(rendered),
        "--review-draft", "720p"], cwd=ROOT, check=True, capture_output=True)
    actual = read_json(rendered / "edit-plans.json")[0]
    assert actual["editPlan"]["timeline"][0]["sourceStartMs"] == 3000
    assert actual["editPlan"]["timeline"][1]["sourceStartMs"] == 0
    media = d.probe(Path(actual["videoFile"]))
    assert abs(media["durationSeconds"] - 9) < .1

    # A reviewed lowering exception must survive the actual renderer; a changed
    # evidence file must stop it before an MP4 can be produced.
    import hashlib
    from PIL import Image
    preview = tmp_path / "reviewed-preview.png"
    Image.new("RGB", (720, 1280)).save(preview)
    plan["subtitles"].update(marginV=282, positionBand="lowered")
    plan["teacherSticker"].update(subtitleBand="lowered", subtitleMarginV=282,
        subtitleAdjustment={"originalPositionRejected": True, "reason": "原位演示物遮挡，静态预览已复核",
            "previewPath": str(preview), "previewSha256": hashlib.sha256(preview.read_bytes()).hexdigest()})
    write_json(plans, [plan])
    lowered = tmp_path / "lowered"
    command = [str(NODE_EXE), str(ROOT / "scripts/newcut.mjs"), "render", "--video", str(video),
        "--transcript", str(transcript), "--plan", str(plans), "--output", str(lowered), "--review-draft", "720p"]
    subprocess.run(command + ["--plan-only", "true"], cwd=ROOT, check=True, capture_output=True)
    resolved_lowered = read_json(lowered / "edit-plans.json")[0]
    assert resolved_lowered["subtitles"]["marginV"] == 282
    assert ",282,1" in Path(resolved_lowered["subtitleFile"]).read_text(encoding="utf-8")
    preview.write_bytes(b"changed-preview")
    rejected = subprocess.run(command, cwd=ROOT, capture_output=True)
    assert rejected.returncode != 0 and not list(lowered.glob("*.mp4"))
    assert "静态预览指纹已变" in rejected.stderr.decode("utf-8")

    # A scoped explicit user approval can omit the sticker without converting
    # AI subtitles into human-approved subtitles.
    from pipeline import sticker_authorization as auth
    approval_dir = tmp_path / "authorization"
    task = {"batchId": "batch", "items": [{"index": 1}]}
    write_json(approval_dir / "teacher-sticker-task.json", task)
    request = auth.make_request(batch_id="batch", index=1, record_id=plan["recordId"],
        evidence_fingerprint="a"*64, task_fingerprint=auth.fingerprint(task),
        task_file="teacher-sticker-task.json", reason="原尺寸所有候选不可用，申请仅本条不放贴片")
    auth.find_approval(approval_dir, request, persist_request=True)
    receipt = auth.record_user_approval(approval_dir, request["requestId"],
        {"decision": "approve", "userReply": "同意仅本条草稿关闭贴片"})
    plan["subtitles"].update(marginV=320, positionBand="standard")
    plan["teacherSticker"] = None
    plan["reviewDraft"]["stickerRequired"] = False
    plan["teacherStickerDisableAuthorization"] = receipt
    plan["teacherStickerDisableEvidenceFingerprint"] = "a"*64
    write_json(plans, [plan])
    authorized = tmp_path / "authorized-omission"
    authorized_command = command.copy()
    authorized_command[authorized_command.index("--output")+1] = str(authorized)
    subprocess.run(authorized_command, cwd=ROOT, check=True, capture_output=True)
    omitted = read_json(authorized / "edit-plans.json")[0]
    assert omitted["teacherSticker"] is None and omitted["reviewDraft"]["humanSubtitlesApproved"] is False
    d.probe(Path(omitted["videoFile"]))


def test_draft_and_formal_late_hook_use_independent_scaled_inputs_and_exact_pts():
    url = (ROOT / "scripts/runtime/cli/render-semantic-plan.mjs").as_uri()
    script = f"""
    import {{buildFilterGraph,buildDraftInputArguments}} from {json.dumps(url)};
    const edit={{outputDurationMs:270000,timeline:[
      {{kind:'hook',sourceStartMs:155830,sourceEndMs:159730,durationMs:3900}},
      {{kind:'body',sourceStartMs:0,sourceEndMs:266100,durationMs:266100}}]}};
    const video={{width:2160,height:3840,fps:30,sampleRate:48000,channelLayout:'stereo'}};
    const draft=buildFilterGraph(edit,{{startMs:0,reviewDraft:{{}}}},{{...video,reviewDraftShortSide:720}},null);
    const formal=buildFilterGraph(edit,{{startMs:0}},video,null);
    const inputs=buildDraftInputArguments(edit,{{startMs:0}},'source.mp4',0);
    console.log(JSON.stringify({{draft,formal,inputs}}));
    """
    result = json.loads(subprocess.check_output([str(NODE_EXE), "--input-type=module", "--eval", script], text=True))
    assert result["draft"].startswith("[0:v]scale=720:1280,trim=start=0.000:end=3.900")
    assert "[1:v]scale=720:1280,trim=start=0.000:end=266.100" in result["draft"]
    assert result["inputs"] == ["-ss","155.83","-t","3.9","-threads","2","-i","source.mp4",
                                "-ss","0","-t","266.1","-threads","2","-i","source.mp4"]
    assert "[0:v]scale=1080:1920,trim=start=0.000:end=3.900" in result["formal"]
    assert "[1:v]scale=1080:1920,trim=start=0.000:end=266.100" in result["formal"]
    assert "setpts=PTS+3.900000/TB[v1]" in result["formal"]
    assert "interleave=nb_inputs=2:duration=longest[vcat]" in result["formal"]
    assert "[a0][a1]concat=n=2:v=0:a=1[aout]" in result["formal"]
    assert "[vcat]scale=1080:1920,fps=" in result["formal"]
