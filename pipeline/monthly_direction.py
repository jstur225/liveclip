"""菲一月运的配色与画面留白分析。只检测位置，不识别人脸身份。"""

from __future__ import annotations

import colorsys
import subprocess
import sys
from pathlib import Path
from statistics import median

import numpy as np

from .config import FFMPEG_BIN, ROOT

# 1080 × 1920 master. The phone reference shows a 930 × 1821 viewport
# with back controls to y=180 and the first playback controls at y≈1395.
# Centre-fill trims about 50 master pixels per side. Leave additional room.
TEXT_LEFT, TEXT_RIGHT = 102, 978
TITLE_TOP, TITLE_BOTTOM = 216, 444
CAPTION_Y, CHAPTER_Y, LINE_Y = 1404, 134, 170
# Center between the phone status row and the title, clear of the back/mini-player buttons.
LINE_LEFT, LINE_RIGHT = 234, 846
ID_MIN, ID_MAX = 1104, 1146


def identity_x(side):
    # Identity artwork includes 55px of transparent outer padding.
    return 48 if side == "left" else 654


def title_glyphs(direction):
    """Fit the whole composition once, preserving spacing throughout entry."""
    glyphs = direction["glyphs"]
    if not glyphs:
        return []
    left = min(x - s / 2 for x, _, s, _ in glyphs)
    right = max(x + s / 2 for x, _, s, _ in glyphs)
    top = min(y - s / 2 for _, y, s, _ in glyphs)
    bottom = max(y + s / 2 for _, y, s, _ in glyphs)
    edge = TEXT_RIGHT - (
        68 if any(l["kind"] == "seal" for l in direction["layers"]) else 0
    )
    scale = min(
        1,
        (edge - TEXT_LEFT) / (right - left),
        (TITLE_BOTTOM - TITLE_TOP) / (bottom - top),
    )
    cx, cy = (left + right) / 2, (top + bottom) / 2
    w, h = (right - left) * scale / 2, (bottom - top) * scale / 2
    tx = max(TEXT_LEFT + w, min(cx, edge - w))
    ty = max(TITLE_TOP + h, min(cy, TITLE_BOTTOM - h))
    return [
        (tx + (x - cx) * scale, ty + (y - cy) * scale, round(s * scale), delay)
        for x, y, s, delay in glyphs
    ]


# The ranges concern hue families, never a prescribed swatch, costume or motif.
ELEMENTS = {
    "木": ("甲乙", "松绿、青绿、竹青", (78, 175)),
    "火": ("丙丁", "朱砂、绛红、暖橙", (340, 26)),
    "土": ("戊己", "赭石、琥珀、土黄", (19, 57)),
    "金": ("庚辛", "金、香槟金、银白", (32, 59)),
    "水": ("壬癸", "靛蓝、黛蓝、墨蓝", (185, 250)),
}


def rgb(color):
    return tuple(c / 255 for c in bytes.fromhex(color[1:]))


def matches(element, color):
    h, s, v = colorsys.rgb_to_hsv(*rgb(color))
    lo, hi = ELEMENTS[element][2]
    if element == "金" and s < 0.16 and v >= 0.55:
        return True
    hue = h * 360
    return (
        s >= 0.13
        and v >= 0.19
        and (lo <= hue <= hi if lo < hi else hue >= lo or hue <= hi)
    )


def luminance(color):
    def linear(v):
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = map(linear, rgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    lo, hi = sorted((luminance(a), luminance(b)))
    return (hi + 0.05) / (lo + 0.05)


def outline(color):
    return max(("#fffaf0", "#121d1a"), key=lambda c: contrast(color, c))


def color_advice(samples):
    guidance = {}
    for element, (stems, name, _) in ELEMENTS.items():
        notes = []
        for key, label in (("clothing", "服装"), ("background", "背景")):
            swatches = [s[key] for s in samples if key in s]
            if not swatches:
                continue
            if sum(matches(element, c) for c in swatches) >= len(swatches) / 2:
                notes.append(label + "同色，拉开明暗并加反差描边")
            elif (
                element in {"木", "火"}
                and sum(matches("火" if element == "木" else "木", c) for c in swatches)
                >= len(swatches) / 2
            ):
                notes.append(
                    label + "形成红绿对比，降低饱和度，少量点题，用米白或墨色过渡"
                )
        guidance[element] = {"stems": stems, "family": name, "notes": notes}
    return guidance


def detector():
    # Existing Windows deployments also carry scikit-image in the cover environment.
    try:
        from skimage.feature import Cascade
    except ModuleNotFoundError:
        cover = ROOT / ".venv-cover" / "Lib" / "site-packages"
        if not cover.is_dir():
            raise
        sys.path.append(str(cover))
        try:
            from skimage.feature import Cascade
        finally:
            sys.path.pop()
    import skimage

    return Cascade(
        str(
            Path(skimage.__file__).parent / "data" / "lbpcascade_frontalface_opencv.xml"
        )
    )


def measure_faces(path):
    model = detector()
    w, h = 270, 480
    cmd = [
        FFMPEG_BIN,
        "-v",
        "error",
        "-i",
        path,
        "-vf",
        f"fps=2,scale={w}:{h},format=gray",
        "-an",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    track = []
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as child:
        while raw := child.stdout.read(w * h):
            frame = np.frombuffer(raw, np.uint8).reshape(h, w).copy()
            found = model.detect_multi_scale(
                img=frame,
                scale_factor=1.08,
                step_ratio=1.1,
                min_size=(55, 55),
                max_size=(215, 215),
                min_neighbor_number=4,
                intersection_score_threshold=0.5,
            )
            usable = [
                r for r in found if 0.20 * h < r["r"] + r["height"] / 2 < 0.76 * h
            ]
            face = max(usable, key=lambda r: r["width"], default=None)
            track.append(
                [int(face[key] * 4) for key in ("c", "r", "width", "height")]
                if face
                else None
            )
        if child.wait():
            raise RuntimeError("月运原片位置分析失败")
    return track


# Positions are in the 1080 x 1920 composition, independent of output resolution.
# Model the tapered jaw rather than treating the corners of a face box as occupied.
def clearance(box, side, y):
    x, top, w, h = box
    cx = x + w / 2
    gaps = []
    for offset, width in ((0, 195), (54, 146), (89, 240)):
        dy = max(0, (y + offset - top - 0.51 * h) / (0.51 * h))
        if dy >= 1:
            continue
        radius = 0.48 * w * (1 - dy * dy) ** 0.5
        room = cx - radius if side == "left" else 1080 - cx - radius
        gaps.append(room - width - TEXT_LEFT)
    return min(gaps, default=1080)


def placement(track):
    valid = [box for box in track if box]
    if not valid:
        return {
            "coverage": 0,
            "side": "right",
            "idY": [ID_MAX],
            "safeTop": 455,
            "warnings": ["未可靠定位人脸，导演需逐帧核查发顶、下巴和人物介绍"],
        }
    warnings = []
    coverage = len(valid) / len(track)
    if coverage < 0.85:
        warnings.append("部分时段未可靠定位人脸，请复看人物活动范围")
    robust = [int(median(c)) for c in zip(*valid)]
    boxes = []
    for i in range(len(track)):
        group = [v for v in track[max(0, i - 1) : i + 2] if v]
        boxes.append([round(median(c)) for c in zip(*group)] if group else robust)

    # One side per shot. Prefer the right unless the name would encroach on the jaw.
    def fit(side):
        return [
            next(
                (
                    y
                    for y in range(ID_MIN, ID_MAX + 1, 6)
                    if clearance(b, side, y) >= 15
                ),
                None,
            )
            for b in boxes
        ]

    options = {side: fit(side) for side in ("right", "left")}
    side = min(options, key=lambda key: options[key].count(None))
    if None in options[side]:
        warnings.append("两侧空间不足，请检查草稿中的人物介绍，必要时先调整原片构图")
    levels = [v or ID_MAX for v in options[side]]
    stable = int(np.percentile(levels, 85))
    if max(levels) - stable <= 18:
        levels = [max(levels)] * len(levels)
    else:
        # Anticipate a larger lean, then settle back slowly. Ordinary nods are ignored.
        peaks = [
            max(stable, max(levels[max(0, i - 1) : i + 2])) for i in range(len(levels))
        ]
        levels = [
            max(max(peaks[max(0, i - 2) : i + 3]) - 16, peaks[i])
            for i in range(len(peaks))
        ]
    safe_top = round(min(y - 0.26 * h for _, y, _, h in boxes) - 22)
    if safe_top < 380:
        warnings.append("头顶留白较少，请缩小题字或移至侧方")
    return {
        "coverage": round(coverage, 3),
        "faceBoxes": boxes,
        "side": side,
        "idY": levels,
        "safeTop": min(455, safe_top),
        "warnings": warnings,
        "centerX": round(median([x + w / 2 for x, _, w, _ in boxes])),
        "bounds": [
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[0] + b[2] for b in boxes),
            max(b[1] + b[3] for b in boxes),
        ],
    }


def identity_top(scene, t):
    levels = scene["idY"]
    pos = min(len(levels) - 1, max(0, t * 2 - 0.5))
    i = int(pos)
    u = pos - i
    return min(
        ID_MAX,
        round(
            levels[i]
            + (levels[min(i + 1, len(levels) - 1)] - levels[i]) * u * u * (3 - 2 * u)
        ),
    )


def scene_hints(path, samples):
    layout = placement(measure_faces(path))
    return {"layout": layout, "palette": color_advice(samples)}


def review(design, hints):
    element = design["title"][1]
    layout = hints["layout"]
    warnings = layout["warnings"] + hints["palette"][element]["notes"]
    if (
        max(
            (y + size / 2 for _, y, size, _ in title_glyphs(design["direction"])),
            default=0,
        )
        > layout["safeTop"]
    ):
        warnings.append("题签可能触及发顶，请结合抽帧重新排字")
    if any(
        (e["box"][1] + e["box"][3] if e.get("box") else design["topY"] + 124)
        > layout["safeTop"]
        for e in design["events"]
        if e.get("mode") != "caption"
    ):
        warnings.append("上方讲解图可能接近发顶，请核对图层位置")
    for event in design["events"]:
        if event["motif"] != "ink" and design["topY"] + 155 > layout["safeTop"]:
            warnings.append("插图下缘可能接近发顶，请复看其实际留白")
            break
    return warnings
