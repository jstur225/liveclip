"""导演编排的实拍镜头与全画幅透明层。时间单位为原片毫秒。"""

import itertools
import re
from functools import lru_cache
from math import cos, pi, sin

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from .monthly_direction import (
    CAPTION_Y,
    TEXT_LEFT,
    TEXT_RIGHT,
    TITLE_BOTTOM,
    TITLE_TOP,
    identity_top,
    identity_x,
)
from .monthly_story import need


def number(v, a, b):
    return type(v) in (int, float) and a <= v <= b


def check_camera(keys, duration):
    need(isinstance(keys, list) and 2 <= len(keys) <= 48, "运镜需要2至48个关键帧")
    last = -1
    for row in keys:
        need(
            isinstance(row, list)
            and len(row) == 4
            and type(row[0]) is int
            and last < row[0] <= duration
            and number(row[1], 1, 1.18)
            and number(row[2], 0, 1080)
            and number(row[3], 0, 1920),
            "检查运镜时间、倍率和焦点",
        )
        last = row[0]
    need(keys[0][0] == 0, "运镜须从第0毫秒开始")


def check_tracks(tracks, start, end, label=""):
    need(isinstance(tracks, list) and 1 <= len(tracks) <= 96, "自由分镜需要有效图层")
    for track in tracks:
        need(
            isinstance(track, dict)
            and {"kind", "frames"}
            <= set(track)
            <= {
                "kind",
                "frames",
                "color",
                "text",
                "ease",
                "reflect",
                "vertical",
                "mirror",
            },
            "检查自由分镜参数",
        )
        k = track["kind"]
        png = isinstance(k, str) and re.fullmatch(r"[\w-]{1,72}\.png", k)
        need(
            png
            or k in ("light", "tide", "mist", "sun", "ribbon", "ink", "hills", "ring"),
            "未知自由图层",
        )
        need(
            track.get("ease", "smooth") in ("smooth", "linear")
            and isinstance(track.get("color", ""), str)
            and re.fullmatch("#[0-9a-fA-F]{6}", track.get("color", "#ffffff"))
            and all(
                type(track.get(b, False)) is bool
                for b in ("mirror", "vertical", "reflect")
            )
            and (png or not ("reflect" in track or "mirror" in track)),
            "检查图层色值、缓动、倒影与朝向",
        )
        if k == "ink":
            need(
                label
                and isinstance(track.get("text"), str)
                and track["text"].strip()
                and track["text"] in label,
                "题字须来自该段已审题签",
            )
        else:
            need("text" not in track and "vertical" not in track, "仅题字层可排字")
        frames = track["frames"]
        need(
            isinstance(frames, list) and 2 <= len(frames) <= 48, "每层需要2至48个关键帧"
        )
        last = start - 1
        for key in frames:
            need(
                isinstance(key, list)
                and len(key) == 6
                and type(key[0]) is int
                and last < key[0] <= end
                and number(key[1], -2160, 3240)
                and number(key[2], -2160, 4080)
                and number(key[3], 12, 320 if k == "ink" else 1800)
                and number(key[4], 0, 1)
                and number(key[5], -360, 360),
                "自由图层关键帧越界或时间未递增",
            )
            last = key[0]


def all_tracks(design):
    yield from design["direction"].get("stage", [])
    for e in design["events"]:
        yield from e.get("stage", [])


def check_region(e):
    region = e.get("region")
    need(
        isinstance(region, list)
        and len(region) == 4
        and all(type(i) is int for i in region),
        "自由情景需要填写动作验收区域",
    )
    x, y, r, b = region
    need(
        0 <= x <= r - 96 and r <= 1080 and 0 <= y <= b - 72 and b <= 1920,
        "动作验收区域越界或过小",
    )
    need(
        any(
            layer["kind"] not in ("light", "ink", "mist", "ring", "ribbon")
            and len({tuple(f[1:]) for f in layer["frames"]}) > 1
            for layer in e["stage"]
        ),
        "情景需要实际变化的主体，不能只用题字或光效",
    )


def interpolate(keys, ms, linear=False):
    if ms <= keys[0][0]:
        return keys[0][1:]
    for a, b in itertools.pairwise(keys):
        if ms <= b[0]:
            u = (ms - a[0]) / (b[0] - a[0])
            if not linear:
                u = (1 - cos(pi * u)) / 2
            return [x + (y - x) * u for x, y in zip(a[1:], b[1:])]
    return keys[-1][1:]


def margins(keys):
    # Interpolate a rectangular source crop, so a changing focus cannot stretch faces.
    return [[ms, x * (1 - 1 / z), y * (1 - 1 / z), 1 - 1 / z] for ms, z, x, y in keys]


def camera_filter(keys, fps):
    if not keys:
        return ""
    rows = margins(keys)

    def expr(i):
        s = f"{rows[0][i]:.10f}"
        for a, b in itertools.pairwise(rows):
            delta = b[i] - a[i]
            if abs(delta) > 1e-10:
                s += f"+({delta / 2:.10f})*(1-cos(PI*clip(((in-1)*1000/{fps}-{a[0]})/{b[0] - a[0]},0,1)))"
        return s

    x, y, r = map(expr, (1, 2, 3))
    right = f"{x}+W*(1-({r}))"
    bottom = f"{y}+H*(1-({r}))"
    return (
        f",perspective=eval=frame:x0='{x}':y0='{y}':x1='{right}':y1='{y}'"
        f":x2='{x}':y2='{bottom}':x3='{right}':y3='{bottom}'"
    )


def focus(layout, keys, t):
    boxes = layout.get("faceBoxes", [])
    if boxes:
        pos = max(0, min(len(boxes) - 1, t * 2 - 0.5))
        i = int(pos)
        a, b = boxes[i], boxes[min(i + 1, len(boxes) - 1)]
        left, top, w, h = [x + (y - x) * (pos - i) for x, y in zip(a, b)]
    else:
        left, top, r, b = layout.get("bounds", [0, 450, 1080, 1360])
        w, h = r - left, b - top
    dx, dy, r = interpolate(margins(keys), t * 1000) if keys else (0, 0, 0)
    return (
        (left + w * 0.5 - dx) / (1 - r),
        (top + h * 0.45 - dy) / (1 - r),
        w / (1 - r),
        h / (1 - r),
    )


def camera_layout(layout, keys):
    """Re-evaluate the speaker card against the reframed face, keeping original boxes for masking."""
    from .monthly_direction import placement

    if not keys:
        return layout
    need(layout.get("faceBoxes"), "缺少可靠的人脸位置，保留原机位或重新检测")
    boxes = []
    for i in range(len(layout["faceBoxes"])):
        x, y, w, h = focus(layout, keys, i * 0.5 + 0.25)
        boxes.append([round(x - w / 2), round(y - 0.45 * h), round(w), round(h)])
    adjusted = placement(boxes)
    adjusted["faceBoxes"] = layout["faceBoxes"]
    adjusted["coverage"] = layout["coverage"]
    adjusted["warnings"] = list(
        dict.fromkeys(layout["warnings"] + adjusted["warnings"])
    )
    if any(x < 0 or x + w > 1080 or y + h > CAPTION_Y - 48 for x, y, w, h in boxes):
        adjusted["warnings"].append("运镜后人脸可能贴边或接近字幕，核对推近峰值与片尾")
    return adjusted


def matte(layout, keys, t):
    # A soft exclusion zone around the subject. No segmentation or replacement.
    x, y, w, h = focus(layout, keys, t)
    mask = Image.new("L", (270, 480), 255)
    d = ImageDraw.Draw(mask)
    d.ellipse(
        (
            (x - w * 0.69 - 27) / 4,
            (y - h * 0.73 - 34) / 4,
            (x + w * 0.69 + 27) / 4,
            (y + h * 0.70 + 20) / 4,
        ),
        fill=0,
    )
    side = layout["side"]
    top = (identity_top(layout, t) - 26) / 4
    left = (identity_x(side) - 12) / 4
    d.rectangle((left, top, left + 100, top + 51), fill=0)
    # The navigation is composited above the title, independent of the caption mask.
    d.rectangle((0, (CAPTION_Y - 76) / 4, 270, (CAPTION_Y + 84) / 4), fill=0)
    return mask.filter(ImageFilter.GaussianBlur(4)).resize(
        (1080, 1920), Image.Resampling.BILINEAR
    )


def fit_ink(layer, x, y, size, angle):
    """Constrain lettering, leaving scenery and transparent sprites full bleed."""
    n = len(layer["text"])
    vertical = layer.get("vertical", False)
    w, h = (1, n) if vertical else (n, 1)
    c, s = abs(cos(angle * pi / 180)), abs(sin(angle * pi / 180))
    dw, dh = w * c + h * s, w * s + h * c
    bottom = TITLE_BOTTOM if y <= TITLE_BOTTOM and not vertical else CAPTION_Y - 90
    size = min(size, (TEXT_RIGHT - TEXT_LEFT) / dw, (bottom - TITLE_TOP) / dh)
    rx, ry = dw * size / 2, dh * size / 2
    return (
        max(TEXT_LEFT + rx, min(x, TEXT_RIGHT - rx)),
        max(TITLE_TOP + ry, min(y, bottom - ry)),
        round(size),
    )


def review_tracks(design, layout):
    """Flag text that the exclusion zones would crop at a readable keyframe."""
    warnings = []
    keys = design["direction"].get("camera")
    for event in design["events"]:
        for layer in event.get("stage", []):
            if layer["kind"] != "ink":
                continue
            text = layer["text"]
            for ms, x, y, size, opacity, angle in layer["frames"]:
                if opacity < 0.6:
                    continue
                x, y, size = fit_ink(layer, x, y, size, angle)
                vertical = layer.get("vertical", False)
                w, h = (
                    (size, len(text) * size) if vertical else (len(text) * size, size)
                )
                mask = matte(layout, keys, ms / 1000)
                theta = angle * pi / 180
                pts = [
                    (
                        round(x + i * w * cos(theta) + j * h * sin(theta)),
                        round(y - i * w * sin(theta) + j * h * cos(theta)),
                    )
                    for i in (-0.47, 0, 0.47)
                    for j in (-0.47, 0, 0.47)
                ]
                if any(
                    not (0 <= u < 1080 and 0 <= v < 1920) or mask.getpixel((u, v)) < 190
                    for u, v in pts
                ):
                    warnings.append(
                        f"{ms / 1000:g} 秒的“{text}”可能被避让区或边缘裁掉，请调整位置或字号"
                    )
                    break
    return warnings


@lru_cache(16)
def sunset(w, color):
    from .monthly_art import blank, glow

    b = blank(w, w)
    glow(b, w / 2, w / 2, w, w, color, 137)
    d = ImageDraw.Draw(b)
    for k in (0.29, 0.34, 0.36):
        p = int(w * k)
        d.arc((p, p, w - p, w - p), 169, 461, fill="#fff4c8be", width=max(1, w // 275))
    p = int(w * 0.31)
    d.ellipse((p, p, w - p, w - p), fill=color + "d4")
    for i in range(23):
        y = int(w * (0.51 + i * 0.007))
        offset = int(w * (0.1 + 0.07 * cos(i * 1.51)))
        d.line(
            (w / 2 - offset, y, w / 2 + offset, y),
            fill="#fffae7aa",
            width=max(1, w // 175),
        )
    return b


@lru_cache(12)
def lake(w, color):
    from .monthly_art import gradient

    return gradient(
        w,
        round(w * 0.38),
        [
            (0, "#edf4ee", 0),
            (round(w * 0.073), "#dae9e7", 105),
            (round(w * 0.15), "#a6c6cd", 201),
            (round(w * 0.265), color, 235),
            (round(w * 0.38) - 1, "#0d3348", 253),
        ],
    )


def tide(w, color, t):
    from .monthly_art import blank, put, rippledata

    b = lake(w, color).copy()
    surf = blank(*b.size)
    d = ImageDraw.Draw(surf)
    for j in range(5):
        pts = [
            (
                x,
                w
                * (
                    0.12
                    + 0.052 * j
                    + 0.012 * sin(x / w * 8 + t * 0.53 + j)
                    + 0.007 * cos(x / w * 17 - t * 0.78 + j)
                ),
            )
            for x in range(-10, w + 12, 7)
        ]
        d.polygon(
            pts + [(w, b.height), (0, b.height)],
            fill=("#15496b30" if j % 2 else "#6498a431"),
        )
        d.line(pts, fill=("#f9e4aba6" if j == 2 else "#f7ffff77"), width=2)
    for x, p, s, phase, length in rippledata:
        y = w * (0.112 + p * 0.27) + 2 * sin(t * s + phase)
        x = x * w / 1080 + 10 * sin(phase + t * 0.62)
        L = length * (0.45 + 0.32 * sin(phase + t)) * (0.5 + p)
        d.line(
            (x - L, y, x + L, y + 1),
            fill=(255, 240, 183, int(83 + 71 * cos(s * t + phase))),
            width=1 + int(p > 0.5),
        )
    put(b, surf, 0, 0)
    return b


def strand(w, c, t, ring):
    from .monthly_art import blank

    h = max(10, round(w * 0.28))
    b = blank(w, h)
    d = ImageDraw.Draw(b)
    if ring:
        for i in range(4):
            u = (t * 0.44 + i * 0.25) % 1
            p = (1 - u) * 0.46
            d.ellipse(
                (p * w, p * h, w - p * w, h - p * h),
                outline=c + f"{round(224 * (1 - u)):02x}",
                width=2,
            )
    else:
        for j in range(8):
            pts = [
                (
                    x,
                    h
                    * (
                        0.5
                        + 0.19 * sin(7 * x / w + 1.3 * t + j * 0.08)
                        + 0.08 * sin(15 * x / w - 0.6 * t)
                        + 0.022 * (j - 4)
                    ),
                )
                for x in range(0, w, 5)
            ]
            d.line(
                pts, fill=c + ("c9" if j == 3 else "53"), width=2 if j % 3 == 0 else 1
            )
        for i in range(24):
            x = w * ((i * 0.618 + t * 0.048) % 1)
            y = h * (0.5 + 0.19 * sin(7 * x / w + 1.3 * t) + 0.15 * cos(i + t))
            r = 1 + 1.6 * (1 + sin(i + t * 1.7))
            d.ellipse((x - r, y - r, x + r, y + r), fill=c + "da")
    return b


def paint(track, ms, plan, canvas):
    from . import monthly_art as a

    frames = track["frames"]
    if not frames[0][0] <= ms < frames[-1][0]:
        return
    x, y, width, k, angle = interpolate(frames, ms, track.get("ease") == "linear")
    if k < 0.004:
        return
    t = ms / 1000
    w = round(width)
    kind = track["kind"]
    c = track.get("color", plan["accent"])
    if kind == "ink":
        x, y, w = fit_ink(track, x, y, width, angle)
        text = track["text"]
        if track.get("vertical"):
            b = a.blank(w * 2, (len(text) + 1) * w)
            for j, ch in enumerate(text):
                a.center(
                    b,
                    a.typ(ch, a.brush, w, c, 1, a.outline(c), 1.3, 5, "#fff2d6", 180),
                    w,
                    (j + 1) * w,
                )
        else:
            b = a.typ(text, a.brush, w, c, 1, a.outline(c), 1.3, 5, "#fff2d6", 180)
    elif kind == "light":
        b = a.radial(w, w, c, 204)
    elif kind == "mist":
        b = a.fog2.resize((w, max(2, w // 6)))
    elif kind == "sun":
        b = sunset(w, c)
    elif kind == "tide":
        b = tide(w, c, t)
    elif kind == "hills":
        b = a.hills.resize((w, w // 3))
    elif kind in ("ribbon", "ring"):
        b = strand(w, c, t, kind == "ring")
    else:
        b = a.illustration(plan["_art"][kind], w)
        if track.get("mirror"):
            b = ImageOps.mirror(b)
    if angle:
        b = b.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    if track.get("reflect"):
        ref = ImageOps.flip(b).resize((b.width, max(3, b.height // 3)))
        for j in range(0, ref.height, 4):
            a.put(
                canvas,
                ref.crop((0, j, ref.width, j + 4)),
                x - b.width / 2 + 6 * sin(t * 3 + j * 0.4),
                y + b.height * 0.29 + j,
                k * 0.38 * (1 - j / ref.height),
            )
    a.center(canvas, b, x, y, k)


def compose(plan, t, tracks, *, silent=False):
    from .monthly_art import blank

    canvas = blank(1080, 1920)
    for track in tracks:
        if not silent or track["kind"] != "ink":
            paint(track, t * 1000, plan, canvas)
    layout = plan.get("_layout", {"side": "right", "idY": [1196]})
    mask = matte(layout, plan["direction"].get("camera"), t)
    canvas.putalpha(ImageChops.multiply(canvas.getchannel("A"), mask))
    return canvas
