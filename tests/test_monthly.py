"""Isolated transport, real monthly controller, caption compiler and publishing checks."""

import os
import shutil
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

import pytest

from pipeline import config, render, subtitle_recheck
from pipeline import monthly as m
from pipeline import monthly_direction as direction
from pipeline import monthly_media as media
from pipeline import workflow as w
from pipeline.core import job as jobs
from pipeline.core.utils import read_json, write_json
from pipeline.subtitle_reader import NO_HIGHLIGHT_MARKER, SubtitleReadbackError

DESIGN = {
    "direction": {
        "concept": "以窗帘留白和一笔青线呼应收束",
        "titleFont": "kai",
        "captionFont": "fang",
        "entry": "unfold",
        "glyphs": [
            [150, 230, 192, 0],
            [345, 278, 185, 95],
            [555, 259, 142, 180],
            [734, 259, 142, 260],
            [902, 259, 142, 350],
        ],
        "layers": [
            {
                "kind": "curve",
                "startMs": 0,
                "endMs": 5000,
                "opacity": 0.8,
                "zone": "bottom",
                "points": [[0, 190], [240, 60], [620, 160], [1080, 40]],
                "color": "#385f56",
                "width": 14,
            }
        ],
    },
    "title": "辛金十二月",
    "accent": "#b38934",
    "topY": 276,
    "atmosphere": 0.95,
    "introMs": 2400,
    "rationale": "白衣配金色，避开发顶",
    "chapters": [{"startMs": 0, "label": "总览"}, {"startMs": 3150, "label": "事业"}],
    "keywords": {"2": "辛金"},
    "events": [
        {
            "startMs": 2450,
            "endMs": 4900,
            "label": "辛金",
            "quote": "辛金",
            "motif": "jade",
            "side": "left",
            "scale": 1.0,
        }
    ],
}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "SOURCE_MANIFEST", tmp_path / "sources.json")
    monkeypatch.setattr(config, "FEISHU_FEIYI_TABLE_ID", "test-table")
    monkeypatch.setattr(config, "FEISHU_BASE_TOKEN", "test-base")
    monkeypatch.setenv("LIVECLIP_ISOLATED_TOPICS_ENABLED", "true")
    monkeypatch.setattr(render, "ROOT", tmp_path)
    monkeypatch.setattr(
        m.fs, "_api", lambda *a, **kw: pytest.fail("unexpected live API")
    )
    video = tmp_path / "clip.mp4"
    if os.environ.get("LIVECLIP_MONTHLY_TEST_CLIP"):
        shutil.copyfile(os.environ["LIVECLIP_MONTHLY_TEST_CLIP"], video)
    else:
        video.write_bytes(b"camera")
        monkeypatch.setattr(
            media,
            "probe",
            lambda p: {"width": 1080, "height": 1920, "durationMs": 5000},
        )
        monkeypatch.setattr(m, "resources", lambda: {"engine": "v1"})

        def inspect(path, duration, frames):
            frames.write_bytes(b"frames")
            return []

        monkeypatch.setattr(m, "inspect_frames", inspect)
        monkeypatch.setattr(
            "pipeline.monthly_direction.measure_faces",
            lambda _: [[222, 675, 580, 580]] * 10,
        )

        def encode(source, output, design, subs, duration, *, draft):
            output.parent.mkdir(exist_ok=True, parents=True)
            output.write_bytes(repr([design, subs, draft]).encode())
            return {"durationMs": duration, "width": 720 if draft else 1080}

        monkeypatch.setattr(m, "render", encode)
    return video


@pytest.fixture
def case(isolated, monkeypatch):
    reference = isolated.with_suffix(".srt")
    reference.write_text("不应直接替换老师的实说", encoding="utf8")
    job = w.ingest(str(isolated), feiyi_monthly=True, reference_script=reference)[
        "batchId"
    ]
    d = jobs.job_dir(job)
    manifest = jobs.read_manifest(job)
    policy = manifest["orchestration"]["feiyiMonthly"]
    reference.write_text("后改的原稿", encoding="utf8")
    assert m.reference_text(d, policy) == "不应直接替换老师的实说"
    assert manifest["isolatedTopics"]["wholeSource"]
    assert manifest["ipProfile"]["id"] == "feiyi"
    utterances = [
        {"start_time": a, "end_time": b, "text": s}
        for a, b, s in [
            (0, 610, "大家好"),
            (610, 2320, "我是你们的菲一老师"),
            (2430, 3780, "辛金的小伙伴"),
            (3780, 5000, "十二月"),
        ]
    ]
    write_json(d / "semantic-source.json", {"result": {"utterances": utterances}})
    write_json(
        d / "semantic-plan.json",
        [{"index": 1, "startUtteranceIndex": 0, "endUtteranceIndex": 3, "hook": None}],
    )
    write_json(d / "feishu-rows.json", {"rows": [{"index": 1, "recordId": "rec1"}]})
    jobs.update_manifest(job, stage="awaiting_selection")
    monkeypatch.setattr(subtitle_recheck, "artifact_is_current", lambda job: True)
    monkeypatch.setattr(subtitle_recheck, "publication_is_current", lambda job: True)
    f = m.fs
    fields = {
        f.COL_BATCH: job,
        f.COL_INDEX: 1,
        f.COL_ACCOUNT: "四柱八字号",
        f.COL_IP: "菲一老师",
        f.COL_TITLE: "辛金十二月",
        f.COL_CONTENT: "\n".join(
            f"[00:00:0{u['start_time'] // 1000}] {u['text']}" for u in utterances
        ),
        f.COL_STATUS: "待选",
        f.COL_SHORT_TITLE: "辛金十二月",
        f.COL_VIDEO_DESCRIPTION: "辛金十二月",
        f.COL_HIGHLIGHT: NO_HIGHLIGHT_MARKER,
        m.FIELD: [{"file_token": "unrelated"}],
    }
    record = {"record_id": "rec1", "fields": fields}

    def api(method, url, payload=None):
        if method == "POST" and "records/search" in url:
            return {"items": [deepcopy(record)]}
        assert url.endswith("/records/rec1")
        if method == "PUT":
            assert list(payload["fields"]) == [m.FIELD]
            fields.update(payload["fields"])
        return {"record": deepcopy(record)}

    def batch(updates, batch_id):
        assert batch_id == job
        for item in updates:
            assert set(item["fields"]) <= {"草稿字幕", f.COL_RENDERED_PATH}
            fields.update(item["fields"])

    def fetch(batch_id):
        row = m.remote(batch_id)[0]
        return [{**row, "renderedPath": fields.get(f.COL_RENDERED_PATH, "")}]

    monkeypatch.setattr(f, "_api", api)
    monkeypatch.setattr(
        f,
        "_selection_fields",
        lambda *_: [
            {"field_name": m.FIELD, "type": 17},
            {"field_name": "草稿字幕", "type": 1},
        ],
    )
    monkeypatch.setattr(f, "fetch_remote_rows", fetch)
    monkeypatch.setattr(f, "batch_update_record_fields", batch)
    monkeypatch.setattr(m.draft, "serial_draft_lock", lambda _: nullcontext())
    monkeypatch.setattr(
        m.draft, "upload_media", lambda video, base, receipt: video.stem
    )
    monkeypatch.setattr(m, "load_publish_lexicon", lambda: None)
    return job, fields


def design(job, proposal=None):
    assert w.next_action(job)["step"] == "monthly_design"
    key = m.run(job, "prepare")["inputHash"]
    write_json(
        jobs.job_dir(job) / "monthly-proposal.json",
        {"inputHash": key, "design": proposal or DESIGN},
    )
    m.run(job, "apply", dry_run=True)
    assert m.load(job)["phase"] == "design"
    m.run(job, "apply")


def upload(job, version=1):
    assert w.next_action(job)["step"] == "monthly_draft"
    m.run(job, "draft", revision=version)
    assert w.next_action(job)["step"] == "monthly_review"


def test_joint_review_and_export(case, monkeypatch):
    job, fields = case
    design(job)
    upload(job)
    directory = jobs.job_dir(job)
    frozen = read_json(directory / "monthly" / "v001" / "plan.json")
    assert frozen["layout"]["side"] == "right"
    monkeypatch.setattr(
        direction, "measure_faces", lambda _: pytest.fail("不要在合审后重新检测")
    )
    assert not (directory / "subtitle-approved-plan.json").exists()
    with pytest.raises(w.WorkflowError):
        m.run(job, "approve", revision=1)
    fields[m.fs.COL_STATUS] = "老师通过"
    fields[m.fs.COL_CONTENT] = fields[m.fs.COL_CONTENT].replace("我是你们的", "我是")
    monkeypatch.setattr(
        subtitle_recheck,
        "artifact_is_current",
        lambda j: pytest.fail("no ASR after draft"),
    )
    assert w.next_action(job)["action"] == "wait_human"
    for signal in ("selection_done", "subtitles_done"):
        with pytest.raises(w.WorkflowError):
            w.signal(job, signal)
    with pytest.raises(w.WorkflowError):
        m.run(job, "final", revision=1)
    assert m.run(job, "approve", revision=1)["edits"] == 1
    assert w.next_action(job)["step"] == "monthly_final"
    frozen = fields[m.fs.COL_CONTENT]
    fields[m.fs.COL_CONTENT] += "改"
    with pytest.raises(w.WorkflowError, match="合审后"):
        m.run(job, "final", revision=1)
    fields[m.fs.COL_CONTENT] = frozen
    result = m.run(job, "final", revision=1)
    assert Path(result["path"]).is_file()
    assert jobs.read_manifest(job)["stage"] == "rendered"
    final = read_json(directory / "subtitle-approved-plan.json")[0]
    assert final["approvedSubtitles"][1]["text"] == "我是菲一老师"
    assert final["wholeSourceRange"] == {"startMs": 0, "endMs": 5000}
    assert final["cleanup"]["removeSourceRangesMs"] == []
    receipt = directory / "monthly" / "v001"
    assert (
        read_json(receipt / "draft-render.json")["planHash"]
        == read_json(receipt / "final-render.json")["planHash"]
    )
    assert fields[m.fs.COL_CONTENT] == frozen
    assert Path(fields[m.fs.COL_RENDERED_PATH]) == Path(result["path"])
    monkeypatch.setattr(w, "feishu_configured", lambda: True)
    monkeypatch.setattr(config, "AUTO_COVER_PIPELINE_ENABLED", True)
    assert w.next_action(job)["step"] == "cover_planning"
    assert w.status(job)["feiyiMonthly"] == {"revision": 1, "phase": "exported"}


@pytest.mark.parametrize(
    "stem,color",
    [
        ("甲木", "#367545"),
        ("乙木", "#086743"),
        ("丙火", "#bb2211"),
        ("丁火", "#9e311b"),
        ("戊土", "#985422"),
        ("己土", "#a66f24"),
        ("庚金", "#B38934"),
        ("辛金", "#e7e6df"),
        ("壬水", "#123968"),
        ("癸水", "#244EB4"),
    ],
)
def test_semantic_palette_and_outline(stem, color):
    assert direction.matches(stem[1], color)
    assert direction.contrast(color, direction.outline(color)) >= 4


def test_wood_keeps_green_across_red_costume_and_green_background(case):
    job, _ = case
    choices = direction.color_advice([{"clothing": "#ad321a", "background": "#028956"}])
    assert "红绿" in choices["木"]["notes"][0]
    assert "同色" in choices["木"]["notes"][1]
    with pytest.raises(w.WorkflowError, match="乙木需用木的色系"):
        design(job, {**DESIGN, "title": "乙木十一月", "accent": "#983818"})
    assert m.load(job)["phase"] == "design"


def test_keep_side_steady_and_smooth_larger_movements():
    slight = [[x, 760, 550, 550] for x in (290, 292, 289, 288, 293, 292)]
    steady = direction.placement(slight)
    assert steady["side"] == "left" and len(set(steady["idY"])) == 1
    assert direction.placement([[370, 770, 550, 550]] * 10)["side"] == "left"
    lean = direction.placement([[230, 760, 550, 550]] * 18 + [[330, 760, 550, 550]] * 3)
    assert lean["side"] == "right" and len(set(lean["idY"])) > 1
    assert all(
        abs(
            direction.identity_top(lean, i / 30)
            - direction.identity_top(lean, (i + 1) / 30)
        )
        <= 5
        for i in range(315)
    )
    assert direction.placement([None] * 3)["warnings"]
    assert direction.placement([[185, 420, 550, 550]] * 3)["safeTop"] < 350


def test_revision_is_scoped_and_old_approval_rejected(case):
    job, fields = case
    design(job)
    upload(job)
    m.run(job, "revise", revision=1, at_ms=3100, reason="缩小玉佩")
    with pytest.raises(w.WorkflowError, match="旧版本"):
        m.run(job, "approve", revision=1)
    modified = deepcopy(DESIGN)
    modified["events"][0]["scale"] = 0.7
    with pytest.raises(w.WorkflowError, match="超出指定"):
        design(job, {**modified, "topY": 255})
    design(job, modified)
    upload(job, 2)
    assert [x["file_token"] for x in fields[m.FIELD]] == ["unrelated", "02_审核草稿"]
    fields[m.fs.COL_STATUS] = "选中"
    fields[m.fs.COL_CONTENT] = fields[m.fs.COL_CONTENT].replace("辛金", "庚金")
    with pytest.raises(w.WorkflowError, match="配图依据"):
        m.run(job, "approve", revision=2)


def test_source_and_record_protection(case):
    job, fields = case
    design(job)
    fields[m.fs.COL_CONTENT] = "[00:00:00] 改字"
    with pytest.raises(w.WorkflowError, match="飞书内容已变"):
        m.run(job, "draft", revision=1)
    fields[m.fs.COL_STATUS] = "老师通过"
    row = m.remote(job)[0]
    with pytest.raises(SubtitleReadbackError):
        m.compile_text(job, row, {"durationMs": 5000}, human=True)
    Path(jobs.read_manifest(job)["sourcePath"]).write_bytes(b"another")
    with pytest.raises(w.WorkflowError, match="源文件"):
        m.run(job, "draft", revision=1)


def test_opt_in_only(isolated):
    origin = '{"instructionText":"按菲一月运录入"}'
    assert w._parse_origin(origin, monthly=True)["materialType"] == "口播素材｜菲一月运"
    with pytest.raises(w.WorkflowError):
        w.ingest(
            str(isolated), origin='{"materialType":"现场素材"}', feiyi_monthly=True
        )
    with pytest.raises(w.WorkflowError):
        w.ingest(str(isolated), ip_id="陈安逸老师", feiyi_monthly=True)
    with pytest.raises(w.WorkflowError):
        w.ingest(str(isolated), reference_script="x")
    ordinary = w.ingest(str(isolated), ip_id="feiyi", whole_source=True)
    assert (
        "feiyiMonthly" not in jobs.read_manifest(ordinary["batchId"])["orchestration"]
    )


def test_pending_review_never_trusts_unattached_or_altered_draft(case):
    job, fields = case
    design(job)
    upload(job)
    fields[m.fs.COL_STATUS] = "选中"
    fields[m.FIELD] = []
    with pytest.raises(w.WorkflowError, match="附件"):
        m.run(job, "approve", revision=1)
    state = m.load(job)
    path = m.version(job, state) / "plan.json"
    plan = read_json(path)
    plan["design"]["topY"] = 210
    write_json(path, plan)
    with pytest.raises(w.WorkflowError, match="视觉计划"):
        m.run(job, "approve", revision=1)
    assert w.next_action(job)["action"] == "wait_human"


def test_caption_timings_and_removed_emphasis():
    text = "这段文字比较长，留出下一段的时间"
    subs = [
        {"sourceStartMs": 100, "sourceEndMs": 2310, "text": text},
        {"sourceStartMs": 2200, "sourceEndMs": 3000, "text": "结尾"},
    ]
    lines = media.captions(subs, {"0": "下一段", "1": "取消"})
    assert "".join(line[2] for line in lines) == text + "结尾"
    assert [line[3] for line in lines if line[3]] == ["下一段"]
    assert lines[-2][1] == lines[-1][0] == 2.2
    assert lines[-1][1] == 3


def test_director_can_omit_all_scenery_or_time_each_layer():
    from pipeline.monthly_art import scene

    plan = alternate("free", "none")
    plan.update(durationMs=5000, events=[])
    d = plan["direction"]
    d["layers"] = []
    chapters = ((0, "总览"),)
    top, bottom = scene(3, plan, chapters, [])
    assert top.getbbox() is None
    assert bottom.crop((0, 540, 1080, 840)).getbbox() is None
    for kind in sorted(media.EFFECTS):
        d["layers"] = [{"kind": kind, "startMs": 2800, "endMs": 4800, "opacity": 1}]
        media.check_direction(d, 5000)
        top, bottom = scene(3.8, plan, chapters, [])
        assert top.getbbox() or bottom.crop((0, 540, 1080, 840)).getbbox(), kind
    assert scene(2.6, plan, chapters, [])[0].getbbox() is None


def test_approved_history_detects_reuse_even_with_renamed_art(case):
    from PIL import Image

    job, fields = case
    proposed = deepcopy(DESIGN)
    proposed["events"][0]["motif"] = "本期.png"
    dest = m.version(job, m.load(job))
    (dest / "art").mkdir(parents=True)
    image = Image.new("RGBA", (32, 32))
    image.putpixel((2, 2), (0, 100, 50, 255))
    image.save(dest / "art" / "本期.png")
    design(job, proposed)
    upload(job)
    assert m.recent_designs("other") == []
    fields[m.fs.COL_STATUS] = "选中"
    m.run(job, "approve", revision=1)
    assert m.recent_designs(job) == []
    history = m.recent_designs("other")
    assert len(history) == 1
    plan = read_json(dest / "plan.json")
    assert m.repeats(plan, history)
    plan["artwork"] = {"改名.png": plan["artwork"]["本期.png"]}
    plan["design"]["events"][0]["motif"] = "改名.png"
    assert any("原图" in note for note in m.repeats(plan, history))
    image.putpixel((12, 12), (60, 20, 50, 255))
    image.save(dest / "art" / "本期.png")
    with pytest.raises(w.WorkflowError, match="视觉计划"):
        m.run(job, "final", revision=1)


def test_director_proposal_requires_original_layout(case):
    job, _ = case
    proposed = deepcopy(DESIGN)
    proposed["direction"]["glyphs"][0][1] = 800
    with pytest.raises(w.WorkflowError, match="题签越界"):
        design(job, proposed)
    task = (jobs.job_dir(job) / "monthly-task.md").read_text(encoding="utf8")
    assert "辛金十二月" not in task and "recentDesigns" in task
    assert "保留实景、常驻身份、字幕与山水" not in task


def alternate(opening="free", nav="overview", emphasis="halo"):
    p = deepcopy(DESIGN)
    p["direction"]["composition"] = {
        "series": "窗影随口播移动",
        "opening": opening,
        "navigation": nav,
        "emphasis": emphasis,
    }
    if opening == "none":
        p["direction"]["glyphs"] = []
    p["direction"]["layers"] = []
    p["events"][0].update(mode="caption", box=[], motif="ink")
    return p


def test_structural_reuse_ignores_new_colours_stems_names_and_same_month():
    older = m.visual_summary({"design": DESIGN})
    p = deepcopy(DESIGN)
    p.update(title="壬水十一月", accent="#124c82")
    p["direction"]["layers"][0]["color"] = "#123456"
    p["events"][0]["motif"] = "水.png"
    assert any("5/5" in warning for warning in m.repeats({"design": p}, [older]))
    p["title"] = "壬水12月"
    assert not m.repeats({"design": p}, [older])
    newer = alternate("none")
    newer["title"] = "壬水十一月"
    assert not m.repeats({"design": newer}, [older])
    assert m.compare(m.studies()[0], m.studies()[1:])


def test_series_stays_separate_from_approval_and_export(case):
    job, fields = case
    proposal = alternate("none")
    design(job, proposal)
    assert not m.recent_designs("other")
    pending = m.recent_designs("other", pending=True)
    assert pending[0]["series"] == "窗影随口播移动"
    assert pending[0]["structure"]["opening"] == "无题"
    upload(job)
    fields[m.fs.COL_STATUS] = "选中"
    m.run(job, "approve", revision=1)
    assert not m.recent_designs("other", pending=True)
    assert m.recent_designs("other") == pending
    m.run(job, "final", revision=1)
    folder = m.folder(job) / "v001"
    assert (
        read_json(folder / "draft-render.json")["planHash"]
        == read_json(folder / "final-render.json")["planHash"]
    )


@pytest.mark.parametrize(
    ("mode", "box"),
    [
        ("column", [55, 90, 260, 330]),
        ("focus", [450, 100, 480, 306]),
        ("phrase", [180, 93, 636, 143]),
        ("caption", []),
    ],
)
def test_reflow_does_not_move_captions_or_identity(mode, box):
    from pipeline.monthly_art import scene

    p = alternate("none", "none", "circle")
    p["events"][0].update(mode=mode, box=box)
    subs = [{"sourceStartMs": 2500, "sourceEndMs": 4800, "text": "辛金"}]
    p["keywords"] = {}
    media.check_design(p, subs, 5000)
    p["durationMs"] = 5000
    top, low = scene(3.7, p, ((0, "本月"),), media.captions(subs, {}))
    assert (top.getbbox() is None) == (mode == "caption")
    assert low.crop((690, 35, 988, 160)).getbbox()
    assert low.crop((210, 288, 850, 364)).getbbox()
    assert not low.crop((0, 410, 1080, 840)).getbbox()
    p["events"][0]["box"] = [25, 280, 300, 340]
    with pytest.raises(w.WorkflowError, match="讲解框越界|字幕批注"):
        media.check_design(
            {k: v for k, v in p.items() if k != "durationMs"}, subs, 5000
        )


def test_legacy_transition_leaves_room_after_chapter_change():
    from pipeline.monthly_art import scene

    p = alternate("none", "transition")
    p.update(durationMs=5000, events=[])

    def pixels(t):
        top, low = scene(t, p, ((0, "本月"),), [])
        assert not low.crop((300, 290, 790, 365)).getbbox()
        return top.crop((300, 90, 790, 180)).getbbox()

    assert pixels(1.5)
    assert not pixels(4.1)


@pytest.mark.parametrize("staged", [False, True])
def test_story_music_and_review_receipts(case, tmp_path, monkeypatch, staged):
    job, fields = case
    fields[m.fs.COL_CONTENT] = fields[m.fs.COL_CONTENT].replace(
        "辛金的小伙伴", "辛金适合复盘"
    )
    proposal = deepcopy(DESIGN)
    proposal["direction"]["beats"] = [
        {"first": 0, "role": "开场", "intent": "认识老师"},
        {"first": 2, "role": "展开", "intent": "回顾经验"},
    ]
    proposal["events"][0].update(
        quote="复盘",
        label="回顾经验",
        motif="ink",
        story={
            "kind": "study",
            "cue": 2,
            "atMs": 3010,
            "finishMs": 4030,
            "before": "合起的卷轴",
            "action": "展开旧卷",
            "after": "圈注要点",
            "silent": "哪一行被圈出？",
        },
    )
    monkeypatch.setattr(m.sound, "LIBRARY", tmp_path)
    track = tmp_path / "test.mp3"
    if os.environ.get("LIVECLIP_MONTHLY_TEST_CLIP"):
        import subprocess

        subprocess.run(
            [
                config.FFMPEG_BIN,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=330:duration=2",
                track,
            ],
            check=True,
        )
    else:
        track.write_bytes(b"music")
    proposal["sound"] = {"tracks": [track.name], "foley": True}
    if staged:
        proposal["direction"]["camera"] = [
            [0, 1, 540, 960],
            [2800, 1.09, 490, 900],
            [5000, 1, 540, 960],
        ]
        proposal["events"][0].update(
            region=[0, 1530, 1080, 1920],
            stage=[
                {
                    "kind": "sun",
                    "color": "#f5ae46",
                    "frames": [
                        [2450, 100, 1710, 560, 1, 0],
                        [4900, 970, 1750, 720, 1, 0],
                    ],
                },
                {
                    "kind": "ink",
                    "text": "回顾",
                    "frames": [
                        [2450, 550, 160, 149, 1, 0],
                        [4900, 680, 200, 170, 1, 0],
                    ],
                },
            ],
        )
    design(job, proposal)
    receipt = jobs.job_dir(job) / "monthly" / "v001"
    assert read_json(receipt / "plan.json")["storyboard"][1]["actions"] == ["study"]
    upload(job)
    if os.environ.get("LIVECLIP_MONTHLY_TEST_CLIP"):
        qa = w.next_action(job)["mediaChecks"]
        assert qa["motion"][0]["cue"] == 2 and Path(qa["silent"]).is_file()
    fields[m.fs.COL_STATUS] = "老师通过"
    text = fields[m.fs.COL_CONTENT]
    fields[m.fs.COL_CONTENT] = text.replace("适合复盘", "不要复盘")
    with pytest.raises(w.WorkflowError, match="否定"):
        m.run(job, "approve", revision=1)
    fields[m.fs.COL_CONTENT] = text
    m.run(job, "approve", revision=1)
    data = track.read_bytes()
    track.write_bytes(b"changed")
    with pytest.raises(w.WorkflowError, match="渲染资源"):
        m.run(job, "final", revision=1)
    track.write_bytes(data)
    m.run(job, "final", revision=1)
    draft = read_json(receipt / "draft-render.json")
    final = read_json(receipt / "final-render.json")
    assert draft["planHash"] == final["planHash"]
    if os.environ.get("LIVECLIP_MONTHLY_TEST_CLIP"):
        assert draft["mix"] == final["mix"]
        assert final["width"] == 1080 and final["qa"]["motion"]


@pytest.mark.parametrize("mode", ["transition", "none", "index", "current"])
def test_new_monthly_design_requires_full_timeline(case, mode):
    job, _ = case
    with pytest.raises(w.WorkflowError, match="完整章节时间轴"):
        design(job, alternate("none", mode))


def test_timeline_survives_pauses_changes_and_last_frame():
    from PIL import Image, ImageDraw

    from pipeline.monthly_art import scene
    from pipeline.monthly_qa import inspect_frame

    p = alternate("none", "overview")
    p.update(durationMs=5000, events=[], _layout={"side": "right", "idY": [1196]})
    chapters = tuple((c["startMs"] / 1000, c["label"]) for c in p["chapters"])
    for i in [0, 36, 94, 95, 149]:
        t = i / 30
        top, low = scene(t, p, chapters, [])
        assert top.crop((234, 105, 540, 160)).getbbox()
        assert top.crop((540, 105, 846, 160)).getbbox()
        assert low.crop((0, 260, 1080, 500)).getbbox() is None
        x = round(234 + 612 * t / 5)
        assert top.getpixel((x, 170))[:3] == tuple(bytes.fromhex(p["accent"][1:]))
        assert top.crop((234, 170, 847, 171)).getchannel("A").getextrema()[0] >= 190
        frame = Image.new("RGBA", (1080, 1920), "#d9d7d2")
        frame.alpha_composite(top)
        frame.alpha_composite(low, (0, 1080))
        preview = frame.convert("RGB").resize((360, 640))
        inspect_frame(preview, i, p, None)
        ImageDraw.Draw(preview).rectangle((78, 31, 179, 53), fill="white")
        with pytest.raises(w.WorkflowError, match="章节时间轴"):
            inspect_frame(preview, i, p, None)


def test_one_global_playhead_for_unequal_chapters():
    from pipeline.monthly_art import scene

    p = alternate("none", "overview")
    p.update(durationMs=84100, events=[])
    chapters = (
        (0, "本月"),
        (19.65, "工作"),
        (29.2, "收入"),
        (36.67, "感情"),
        (50.88, "寄语"),
    )
    for t in (0, 19.64, 19.65, 29.19, 29.2, 36.66, 36.67, 42.05, 50.87, 50.88, 84.07):
        top, _ = scene(t, p, chapters, [])
        single, _ = scene(t, p, ((0, "本月"),), [])
        # The line must be identical even when the same clip is re-chaptered.
        box = (234, 167, 847, 174)
        assert top.crop(box).tobytes() == single.crop(box).tobytes()
        pixels = top.crop((234, 170, 847, 171))
        assert pixels.getchannel("A").getextrema()[0] >= 190
        end = round(612 * t / 84.1)
        played = tuple(bytes.fromhex(p["accent"][1:]))
        for i in range(613):
            if i < end - 7 or i == end:
                assert pixels.getpixel((i, 0))[:3] == played
            elif i > end + 7:
                assert pixels.getpixel((i, 0))[:3] != played


@pytest.mark.parametrize("entry", ["rise", "sweep", "unfold", "fade"])
@pytest.mark.parametrize("side", ["left", "right"])
def test_phone_controls_clear_readable_text(entry, side):
    from pipeline import monthly_art as art

    p = alternate("free", "overview", "line")
    p.update(durationMs=5000, events=[], _layout={"side": side, "idY": [1256]})
    p["direction"]["entry"] = entry
    p["direction"]["layers"] = [
        {"kind": "seal", "startMs": 0, "endMs": 2000, "opacity": 1}
    ]
    chapters = tuple(
        (i, word) for i, word in enumerate(("本月", "工作", "收入", "感情", "寄语"))
    )
    lines = [(0, 5, "复盘总结自身过往经验重点", "过往经验重点")]
    for t in (0.25, 0.55, 1.3):
        top, low = art.scene(t, p, chapters, lines)
        rail = (
            top.crop((0, 0, 1080, 200))
            .getchannel("A")
            .point(lambda a: 255 if a > 180 else 0)
        )
        left, first, right, last = rail.getbbox()
        assert 225 <= left < right <= 855 and 99 <= first < last <= 180
        for layer, offset in ((top.crop((0, 200, 1080, top.height)), 200), (low, 1080)):
            # Ignore the diffuse glow. Check against the phone viewport, independently of renderer constants.
            x, y, r, b = (
                layer.getchannel("A").point(lambda v: 255 if v > 180 else 0).getbbox()
            )
            assert x >= 94 and r <= 986
            assert y + offset >= 204 and b + offset <= 1465
        assert top.crop((234, 170, 847, 171)).getchannel("A").getextrema()[0] >= 190
        assert low.crop((200, 310, 880, 340)).getchannel("A").getextrema()[1] > 230
