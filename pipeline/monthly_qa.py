"""Decode the actual delivery. Compare visible ink to expected masks; do not infer human approval."""

import itertools
import json
import subprocess
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from .config import FFMPEG_BIN, FFPROBE_BIN
from .monthly_art import FONTS, identity, nav
from .monthly_direction import (
    CAPTION_Y,
    CHAPTER_Y,
    LINE_LEFT,
    LINE_RIGHT,
    identity_top,
    identity_x,
)
from .monthly_sound import measure
from .monthly_story import need

FPS = 30
W, H = 360, 640
CAPTION_ROW = (CAPTION_Y - 57) // 3
CHAPTER_ROW = (CHAPTER_Y - 41) // 3
CHAPTER_WIDTH = (LINE_RIGHT - LINE_LEFT) // 3


def samples(plan, lines, count):
    frames = {0, 1, 2, count - 1, *range(0, count, FPS)}
    for a, b, _, _ in lines:
        frames.add(round((a + b) * FPS / 2))
    for e in plan["events"]:
        a, b = e["startMs"], e["endMs"]
        if "story" in e:
            s = e["story"]
            for ms in (
                s["atMs"] - 100,
                (s["atMs"] + s["finishMs"]) / 2,
                s["finishMs"] + 150,
            ):
                frames.add(round(ms * FPS / 1000))
        else:
            frames.add(round((a + b) * FPS / 2000))
    return {i for i in frames if 0 <= i < count}


def reference(top, base):
    return tuple(
        np.array(img.crop(box).convert("LA").resize(size, Image.Resampling.BOX))
        for img, box, size in (
            (top, (0, 0, 1080, 459), (360, 153)),
            (
                base,
                (0, CAPTION_ROW * 3 - 1080, 1080, CAPTION_ROW * 3 - 1080 + 111),
                (360, 37),
            ),
        )
    )


def ink_error(actual, expected):
    mask = expected[:, :, 1] > 224
    if mask.sum() < 15:
        return None
    return round(
        float(np.abs(actual[mask].astype("f") - expected[:, :, 0][mask]).mean()), 2
    )


@lru_cache(16)
def id_mask(face, side, offset):
    img = Image.new("RGBA", (381, 192))
    img.alpha_composite(identity(FONTS[face], side), (0, offset))
    return np.array(img.convert("LA").resize((127, 64), Image.Resampling.BOX))


@lru_cache(16)
def timeline_mask(chapters, index, accent):
    # Align the text rows to the same 3:1 sampling grid as the decoded picture.
    img = nav(index, chapters, accent)
    strip = img.crop((24, 0, img.width - 24, 69))
    return np.array(
        strip.convert("LA").resize((CHAPTER_WIDTH, 23), Image.Resampling.BOX)
    )


def inspect_frame(frame, i, plan, ref):
    grey = np.asarray(frame.convert("L"))
    need(
        grey[155:380].mean() > 5 or grey[155:380].std() > 5,
        f"第 {i} 帧主体黑屏，请核对原片",
    )
    layout = plan["_layout"]
    side = layout["side"]
    x = identity_x(side) // 3
    y, offset = divmod(identity_top(layout, i / FPS) - 24, 3)
    expected = id_mask(plan["direction"]["titleFont"], side, offset)
    region = grey[y : y + 64, x : x + 127]
    errors = []
    for a, b in ((4, 25), (25, 38), (38, 51)):
        err = ink_error(region[a:b], expected[a:b])
        need(err is not None and err < 38, f"第 {i} 帧人物介绍缺失或被遮挡，误差 {err}")
        errors.append(err)
    if (
        plan["direction"].get("composition", {}).get("navigation", "overview")
        == "overview"
    ):
        chapters = tuple((c["startMs"], c["label"]) for c in plan["chapters"])
        index = max(
            j for j, (start, _) in enumerate(chapters) if start * FPS <= i * 1000
        )
        guide = timeline_mask(chapters, index, plan["accent"])
        strip = grey[CHAPTER_ROW : CHAPTER_ROW + 23, LINE_LEFT // 3 : LINE_RIGHT // 3]
        for j in range(len(chapters)):
            span = slice(
                j * CHAPTER_WIDTH // len(chapters),
                (j + 1) * CHAPTER_WIDTH // len(chapters),
            )
            err = ink_error(strip[:, span], guide[:, span])
            need(
                err is not None and err < 45,
                f"第 {i} 帧章节时间轴缺失或被遮挡，请检查{chapters[j][1]}",
            )
            errors.append(err)
    if ref:
        for what, actual, target in (
            ("题图", grey[:153], ref[0]),
            ("字幕", grey[CAPTION_ROW : CAPTION_ROW + 37], ref[1]),
        ):
            err = ink_error(actual, target)
            if err is not None:
                need(err < 48, f"第 {i} 帧{what}与计划不符，误差 {err}")
                errors.append(err)
    return max(errors)


def silent_sheet(plan, path):
    from .monthly_moves import vignette
    from .monthly_stage import compose

    stories = [e for e in plan["events"] if "story" in e]
    if not stories:
        return
    sheet = Image.new("RGB", (1080, len(stories) * 240), "#efece2")
    for row, event in enumerate(stories):
        s = event["story"]
        stages = []
        for col, u in enumerate((0, 0.5, 1)):
            if "stage" in event:
                ms = (
                    s["atMs"] - 100,
                    (s["atMs"] + s["finishMs"]) / 2,
                    s["finishMs"] + 150,
                )[col]
                tile = compose(plan, ms / 1000, event["stage"], silent=True).crop(
                    event["region"]
                )
                tile.thumbnail((360, 240))
                stages.append(np.array(tile, dtype="f"))
            else:
                tile = vignette(s["kind"], u, plan["accent"])
            sheet.paste(
                tile,
                (
                    col * 360 + (360 - tile.width) // 2,
                    row * 240 + (240 - tile.height) // 2,
                ),
                tile,
            )
        for a, b in itertools.pairwise(stages):
            need(
                float(np.mean(np.abs(a - b) > 25)) > 0.003,
                "遮字后情景主体未有效变化，请复核位置和时间",
            )
    sheet.save(path, quality=94)


def action_frames(plan):
    """Isolate the illustration from the neighbouring title on the decoded frames."""
    checks = {}
    for e in plan["events"]:
        if "story" not in e:
            continue
        s = e["story"]
        x = 843 if e["side"] == "right" else 237
        y = plan["topY"]
        w = round(166 * e["scale"])
        h = round(110 * e["scale"])
        crop = ((x - w) // 3, (y - h) // 3, (x + w) // 3, (y + h) // 3)
        if "region" in e:
            crop = tuple(v // 3 for v in e["region"])
        for ms in (
            s["atMs"] - 100,
            (s["atMs"] + s["finishMs"]) / 2,
            s["finishMs"] + 150,
        ):
            checks[round(ms * FPS / 1000)] = ((s["cue"], s["atMs"]), crop)
    return checks


def verify(path, plan, refs, output, mixed):
    duration = plan["durationMs"]
    info = json.loads(
        subprocess.check_output(
            [FFPROBE_BIN, "-v", "error", "-show_streams", "-of", "json", path]
        )
    )
    streams = info["streams"]
    v = next(s for s in streams if s["codec_type"] == "video")
    a = next(s for s in streams if s["codec_type"] == "audio")
    delta = round((float(a["duration"]) - float(v["duration"])) * 1000)
    need(
        abs(delta) <= 120
        and abs(float(a.get("start_time", 0)) - float(v.get("start_time", 0))) < 0.065,
        "成片音画起点或时长偏差过大",
    )
    audio = measure(path)
    if mixed:
        need(audio["truePeakDb"] <= -0.25, "混音编码后真峰值超限，请降低伴奏或峰值")
    warnings = list(plan["_layout"].get("warnings", []))
    if audio["truePeakDb"] > 0 or not -24 <= audio["lufs"] <= -10:
        warnings.append("响度或真峰值需复听")
    count = round(float(v["duration"]) * FPS)
    actions = action_frames(plan)
    views = {}
    shots = {
        0,
        1,
        2,
        count - 1,
        round(plan["introMs"] * FPS / 2000),
        *actions,
        *(round(row[0] * FPS / 1000) for row in plan["direction"].get("camera", [])),
    }
    for e in plan["events"]:
        if "story" not in e:
            shots.add(round((e["startMs"] + e["endMs"]) * FPS / 2000))
    shots = sorted(j for j in shots if 0 <= j < count)
    sheet = Image.new("RGB", (4 * 270, ((len(shots) + 3) // 4) * 504), "#15202d")
    draw = ImageDraw.Draw(sheet)
    cmd = [
        FFMPEG_BIN,
        "-v",
        "error",
        "-xerror",
        "-i",
        path,
        "-an",
        "-vf",
        f"scale={W}:{H}",
        "-vsync",
        "0",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "-",
    ]
    worst = 0
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        try:
            for i in range(count):
                data = proc.stdout.read(W * H * 3)
                need(len(data) == W * H * 3, f"第 {i} 帧解码不完整")
                frame = Image.frombytes("RGB", (W, H), data)
                worst = max(worst, inspect_frame(frame, i, plan, refs.get(i)))
                if i in actions:
                    cue, crop = actions[i]
                    views.setdefault(cue, []).append(
                        np.asarray(frame.crop(crop).convert("L"), dtype="f")
                    )
                if i in shots:
                    j = shots.index(i)
                    x, y = j % 4 * 270, j // 4 * 504
                    sheet.paste(frame.resize((270, 480)), (x, y))
                    draw.text(
                        (x + 6, y + 484),
                        f"{i / FPS:07.2f}s    frame {i}",
                        fill="#fff3dc",
                        font_size=15,
                    )
            need(not proc.stdout.read(1) and proc.wait() == 0, "帧数不符或解码失败")
        finally:
            if proc.poll() is None:
                proc.kill()
    need(
        abs(count - duration * 0.03) <= 2 and set(refs).issubset(range(count + 1)),
        "成片短帧",
    )
    movement = []
    for (cue, at), frames in views.items():
        need(len(frames) == 3, "情景动作缺帧")
        diff = [
            round(float(np.mean(np.abs(a - b) > 25)), 4)
            for a, b in itertools.pairwise(frames)
        ]
        need(min(diff) > 0.004, f"第 {cue} 句情景动作变化不足，请检查动画")
        movement.append({"cue": cue, "atMs": at, "changedArea": diff})
    proof = Path(output).with_suffix(".proof.jpg")
    sheet.save(proof, quality=93)
    silent = Path(output).with_suffix(".silent.jpg")
    silent_sheet(plan, silent)
    return {
        "frames": count,
        "checkedOverlays": sum(i < count for i in refs),
        "maxInkError": worst,
        "audioDeltaMs": delta,
        "motion": movement,
        "questions": [e["story"]["silent"] for e in plan["events"] if "story" in e],
        "audio": audio,
        "proof": str(proof),
        "silent": str(silent) if any("story" in e for e in plan["events"]) else None,
        "warnings": warnings,
        "humanReview": "pending",
    }
