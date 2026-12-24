"""Exercise semantic direction, animated changes, mix and delivery checks offline."""

from copy import deepcopy

import numpy as np
import pytest
from PIL import Image

from pipeline import monthly_media as media
from pipeline import monthly_qa as qa
from pipeline import monthly_sound as sound
from pipeline import monthly_story as story
from pipeline.monthly_moves import vignette
from pipeline.workflow import WorkflowError


def example():
    subs = [
        {"text": "壬水十二月", "sourceStartMs": 0, "sourceEndMs": 2000},
        {"text": "在工作上", "sourceStartMs": 2000, "sourceEndMs": 3100},
        {"text": "适合复盘", "sourceStartMs": 3100, "sourceEndMs": 4800},
        {"text": "总结一下", "sourceStartMs": 5500, "sourceEndMs": 8000},
    ]
    design = {
        "title": "壬水十二月",
        "topY": 246,
        "introMs": 1500,
        "accent": "#154786",
        "atmosphere": 0.8,
        "chapters": [
            {"startMs": 0, "label": "开篇"},
            {"startMs": 2000, "label": "工作"},
        ],
        "direction": {
            "titleFont": "brush",
            "captionFont": "fang",
            "concept": "阅卷",
            "layers": [],
            "glyphs": [[130 + i * 200, 210, 144, 20 * i] for i in range(5)],
            "entry": "rise",
            "beats": [
                {"first": 0, "role": "开场", "intent": "日主与月令"},
                {"first": 1, "role": "展开", "intent": "复盘经验"},
                {"first": 3, "role": "收束", "intent": "回顾重点"},
            ],
        },
        "rationale": "卷中圈注",
        "keywords": {"2": "复盘"},
        "events": [
            {
                "startMs": 2400,
                "endMs": 5300,
                "quote": "复盘",
                "motif": "ink",
                "side": "left",
                "label": "复盘",
                "scale": 1,
                "story": {
                    "kind": "study",
                    "cue": 2,
                    "atMs": 3250,
                    "finishMs": 4450,
                    "before": "卷轴合拢",
                    "action": "翻看旧卷",
                    "after": "圈出重点",
                    "silent": "圈出哪一列？",
                },
            }
        ],
        "sound": {"tracks": [], "foley": False},
    }
    return design, subs


def test_board_and_hints_follow_speech():
    d, s = example()
    media.check_design(d, s, 8000)
    assert story.analyze(s)[1]["actions"] == ["study"]
    rows = story.board(d, s, 8000)
    assert [r["startMs"] for r in rows] == [0, 2000, 5500]
    assert rows[1]["actions"] == ["study"]
    assert rows[-1]["endMs"] == 8000
    assert len(qa.action_frames(d)) == 3
    s[1]["text"] = "本月不建议"
    assert not story.evidence_matches(
        "study", [s[0], s[1], {**s[2], "text": "复盘"}], 2
    )


@pytest.mark.parametrize(
    "bad",
    [
        "总览",
        "跨段",
        "过短",
        "否定",
        "无依据",
        "丢失动作",
        "漏掉首句",
        "错时",
        "未知动作",
    ],
)
def test_story_rejects_inconsistent_plans(bad):
    d, s = example()
    beats = d["direction"]["beats"]
    event = d["events"][0]
    move = event["story"]
    if bad == "总览":
        beats[1]["role"] = "总览"
    if bad == "跨段":
        event["endMs"] = 5800
    if bad == "过短":
        move["finishMs"] = 4800
    if bad == "否定":
        s[2]["text"] = "不要复盘"
    if bad == "无依据":
        move["kind"] = "join"
    if bad == "丢失动作":
        move["action"] = move["before"]
    if bad == "漏掉首句":
        beats.pop(0)
    if bad == "错时":
        move["atMs"] = 3000
    if bad == "未知动作":
        move["kind"] = "custom"
    with pytest.raises(WorkflowError):
        media.check_design(d, s, 8000, final=True)


@pytest.mark.parametrize(
    ("kind", "text", "opposite"),
    [
        ("join", "双方合作", "不要与人合作"),
        ("prune", "精简社交", "避免精简"),
        ("pace", "不必跟风冲刺", "必须冲刺"),
        ("save", "建议储蓄", "不建议储蓄"),
        ("steady", "先稳住", "不再稳守"),
        ("study", "回顾这段经历", "别再回顾"),
    ],
)
def test_motion_and_direction(kind, text, opposite):
    assert story.matches(kind, text)
    assert not story.matches(kind, opposite)
    initials = [vignette(kind, t, "#134977") for t in [0, 0.5, 1]]
    assert len({f.tobytes() for f in initials}) == 3
    assert all(f.getbbox() and f.getpixel((0, 0))[3] == 0 for f in initials)


def test_mix_follows_voice_and_keeps_music_below_cap(tmp_path, monkeypatch):
    d, _ = example()
    rate = sound.RATE
    voice = np.zeros((rate * 8, 2), dtype="f")
    voice[3 * rate : 5 * rate] = 0.15
    duck = sound.envelope(voice)
    assert duck[4 * rate] < duck[2 * rate] == duck[6 * rate] == 1
    tracks = {"a.mp3": "a", "b.mp3": "b"}
    monkeypatch.setattr(sound, "library", lambda: tracks)
    monkeypatch.setattr(sound, "measure", lambda **kw: {"lufs": -16, "truePeakDb": -3})
    monkeypatch.setattr(
        sound,
        "decode",
        lambda p, t: (
            voice
            if p == "voice"
            else np.full((rate, 2), 0.2 if p == "a" else 0.4, dtype="f")
        ),
    )
    d["sound"] = {"tracks": list(tracks), "foley": True}
    d["durationMs"] = 8000
    dest = tmp_path / "out.raw"
    report = sound.mix("voice", d, dest)
    assert report["effects"] == [{"kind": "paper", "atMs": 3250}]
    assert [r["startMs"] for r in report["tracks"]] == [0, 2000]
    bed = np.fromfile(dest, dtype="f").reshape(-1, 2) - voice
    assert bed[0, 0] == pytest.approx(0) and bed[-1, 0] == pytest.approx(0)
    assert bed[rate, 0] == pytest.approx(0.03)
    assert bed[rate * 4, 0] == pytest.approx(0.06 * 0.66)
    assert 0.03 < bed[int(rate * 2.5), 0] < 0.06
    d["sound"]["tracks"] = ["a.mp3"] * 2
    d["sound"]["foley"] = False
    report = sound.mix("voice", d, dest)
    assert len(report["tracks"]) == 1 and not report["effects"]


def test_music_binding_is_local_and_detects_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(sound, "LIBRARY", tmp_path)
    d, _ = example()
    assert sound.bind(d) == {}
    d["sound"]["tracks"] = ["../x.mp3"]
    with pytest.raises(WorkflowError):
        sound.bind(d)
    d["sound"]["tracks"] = ["x.mp3"]
    with pytest.raises(WorkflowError):
        sound.bind(d)
    path = tmp_path / "x.mp3"
    path.write_bytes(b"1")
    first = sound.bind(d)
    path.write_bytes(b"2")
    assert sound.bind(d) != first


def test_actual_image_rejects_black_or_missing_identity():
    d, _ = example()
    d["_layout"] = {"side": "right", "idY": [1196]}
    for color, reason in [
        ("black", "黑屏"),
        ("white", "人物介绍"),
        ("#ababab", "人物介绍"),
    ]:
        with pytest.raises(WorkflowError, match=reason):
            qa.inspect_frame(Image.new("RGB", (360, 640), color), 0, d, None)


def test_preview_masks_and_foley_are_reproducible():
    d, s = example()
    original = deepcopy(d)
    points = qa.samples(d, media.captions(s, d["keywords"]), 240)
    assert {0, 1, 2, 239, *qa.action_frames(d)} <= points
    for name in ["paper", "water", "coin", "wood"]:
        assert np.array_equal(sound.effect(name), sound.effect(name))
    assert original == d


def staged_design():
    d, s = example()
    d["direction"]["camera"] = [
        [0, 1, 540, 960],
        [3450, 1.12, 350, 830],
        [8000, 1, 540, 960],
    ]
    d["direction"]["stage"] = [
        {
            "kind": "light",
            "color": "#f4cb94",
            "frames": [[0, 940, 950, 720, 0.5, 0], [8000, 920, 1210, 690, 0.5, 0]],
        }
    ]
    e = d["events"][0]
    e["story"]["kind"] = "original"
    e["region"] = [0, 1560, 1080, 1920]
    e["stage"] = [
        {
            "kind": "test.png",
            "frames": [[2400, 105, 1740, 213, 1, -10], [5300, 880, 1690, 298, 1, 4]],
            "reflect": True,
        },
        {
            "kind": "ink",
            "text": "复盘",
            "frames": [
                [2400, 880, 270, 120, 0, 0],
                [3000, 880, 270, 135, 1, 0],
                [5300, 880, 270, 135, 1, 0],
            ],
            "vertical": True,
        },
    ]
    return d, s


def test_director_stage_motion_and_coverage(tmp_path):
    from PIL import ImageDraw

    from pipeline import monthly as controller
    from pipeline import monthly_art as art
    from pipeline import monthly_direction as direction
    from pipeline import monthly_stage as stage

    d, s = staged_design()
    media.check_design(d, s, 8000)
    (tmp_path / "art").mkdir()
    file = tmp_path / "art" / "test.png"
    tile = Image.new("RGBA", (190, 190))
    ImageDraw.Draw(tile).ellipse((5, 7, 186, 174), fill="#654123")
    tile.save(file)
    assert controller.artwork(tmp_path, d) == {"test.png": media.sha(file)}
    d["_art"] = {"test.png": str(file)}
    d["_layout"] = direction.placement([[142, 650, 540, 540]] * 16)
    d["durationMs"] = 8000
    layout = stage.camera_layout(d["_layout"], d["direction"]["camera"])
    assert layout["bounds"] != d["_layout"]["bounds"]
    x, y, w, h = stage.focus(layout, d["direction"]["camera"], 3.45)
    assert w == pytest.approx(540 * 1.12) and h == pytest.approx(w)
    assert x == pytest.approx(350 + (142 + 270 - 350) * 1.12)
    assert (
        stage.matte(layout, d["direction"]["camera"], 3.45).getpixel(
            (round(x), round(y))
        )
        == 0
    )
    d["_layout"] = layout
    top, base = art.scene(3.45, d, ((0, "开篇"), (2, "工作")), media.captions(s, {}))
    assert top.height == 1080 and base.height == 840
    assert top.getpixel((1000, 1010))[3] and base.getpixel((1000, 0))[3]
    assert not top.getpixel((410, 905))[3]
    assert {box for _, box in qa.action_frames(d).values()} == {(0, 520, 360, 640)}
    qa.silent_sheet(d, tmp_path / "silent.jpg")
    assert (tmp_path / "silent.jpg").is_file()
    d["events"][0]["region"] = [0, 0, 1080, 450]
    with pytest.raises(WorkflowError, match="遮字"):
        qa.silent_sheet(d, tmp_path / "bad.jpg")


@pytest.mark.parametrize(
    "failure",
    [
        "unsigned",
        "timing",
        "text",
        "oversize",
        "negative",
        "cross",
        "still",
        "camera",
        "outside",
        "pose",
    ],
)
def test_invalid_director_stage(failure):
    d, s = staged_design()
    e = d["events"][0]
    obj, word = e["stage"]
    if failure == "unsigned":
        obj["kind"] = "../test.png"
    if failure == "timing":
        obj["frames"][1][0] = 2400
    if failure == "text":
        word["text"] = "错误文字"
    if failure == "oversize":
        word["frames"][0][3] = 1400
    if failure == "negative":
        obj["frames"][0][4] = -0.4
    if failure == "cross":
        obj["frames"][0][0] = 2000
    if failure == "still":
        obj["frames"][1][1:] = obj["frames"][0][1:]
    if failure == "camera":
        d["direction"]["camera"][1][1] = 1.5
    if failure == "outside":
        e["region"][2] = 1081
    if failure == "pose":
        e.pop("stage")
    with pytest.raises(WorkflowError):
        media.check_design(d, s, 8000)


def test_cam_motion_is_real_and_matches_coordinates():
    import subprocess
    from pathlib import Path

    from pipeline import monthly_stage as stage
    from pipeline.config import FFMPEG_BIN

    if not Path(FFMPEG_BIN).exists():
        pytest.skip("requires project FFmpeg")
    keys = [[0, 1, 540, 960], [1000, 1.16, 540, 960], [2000, 1, 540, 960]]
    cmd = [
        FFMPEG_BIN,
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=black:s=1080x1920:r=5:d=2.2",
        "-vf",
        "drawbox=x=728:y=940:w=40:h=40:c=white:t=fill"
        + stage.camera_filter(keys, 5)
        + ",scale=270:480",
        "-pix_fmt",
        "gray",
        "-f",
        "rawvideo",
        "-",
    ]
    frames = np.frombuffer(subprocess.check_output(cmd), np.uint8).reshape(-1, 480, 270)
    for i in (0, 3, 5, 8, 10):
        shift, _, r = stage.interpolate(stage.margins(keys), i * 200)
        assert np.nonzero(frames[i] > 128)[1].mean() == pytest.approx(
            (748 - shift) / (4 * (1 - r)) - 0.5, abs=0.85
        )


def test_camera_rechecks_identity_and_flags_occluded_type():
    from pipeline import monthly_direction as direction
    from pipeline import monthly_stage as stage
    from pipeline.monthly_composition import structure

    d, _ = staged_design()
    keys = d["direction"]["camera"]
    with pytest.raises(WorkflowError, match="人脸"):
        stage.camera_layout(direction.placement([None] * 10), keys)
    original = direction.placement([[230, 650, 520, 520]] * 16)
    layout = stage.camera_layout(original, keys)
    assert not stage.review_tracks(d, layout)
    assert "自由分镜前景" in structure(d)["cues"]
    assert "运镜" in structure(d)["cues"]
    word = d["events"][0]["stage"][1]
    word["frames"][1][1:3] = [510, 835]
    assert "复盘" in stage.review_tracks(d, layout)[0]
    word["frames"][1][1:3] = [550, 1454]
    assert "复盘" in stage.review_tracks(d, layout)[0]
    assert layout["faceBoxes"] == original["faceBoxes"]


def test_stage_ink_preserves_caption_and_figure():
    from pipeline import monthly_art as art
    from pipeline import monthly_direction as direction
    from pipeline import monthly_stage as stage

    d, s = staged_design()
    d["events"] = []
    d["durationMs"] = 8000
    d["_layout"] = direction.placement([[142, 650, 540, 540]] * 16)
    d["direction"]["stage"] = [
        {
            "kind": "light",
            "frames": [[0, 700, 1260, 1400, 1, 0], [8000, 620, 1290, 1400, 1, 0]],
        }
    ]
    mask = stage.matte(d["_layout"], d["direction"]["camera"], 3.2)
    assert mask.getpixel((540, 1404)) == 0
    assert mask.getpixel((540, 1434)) == 0
    assert mask.getpixel((910, direction.identity_top(d["_layout"], 3.2) + 105)) == 0
    normal = deepcopy(d)
    normal["direction"].pop("stage")
    args = (((0, "开篇"), (2, "工作")), media.captions(s, {}))
    _, lower = art.scene(3.2, d, *args)
    _, plain = art.scene(3.2, normal, *args)
    for rect in [(220, 307, 848, 339), (750, 70, 988, 132)]:
        assert lower.crop(rect).tobytes() == plain.crop(rect).tobytes()
