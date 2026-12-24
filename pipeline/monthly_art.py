"""Deterministic Chinese landscape layers on the original 9:16 camera frame."""

import random
from functools import lru_cache
from math import cos, pi, sin
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from .monthly_direction import (
    CAPTION_Y,
    CHAPTER_Y,
    LINE_LEFT,
    LINE_RIGHT,
    LINE_Y,
    TEXT_LEFT,
    TEXT_RIGHT,
    TITLE_BOTTOM,
    TITLE_TOP,
    identity_top,
    identity_x,
    outline,
    title_glyphs,
)

P = Path(__file__).resolve().parents[1] / "assets" / "feiyi-monthly"

S = 2
fang = "C:/Windows/Fonts/simfang.ttf"
kai = "C:/Windows/Fonts/simkai.ttf"
sans = "C:/Windows/Fonts/msyhbd.ttc"
brush = str(P / "MaShanZheng-Regular.ttf")
ink = "#192f2b"
red = "#a3311c"
ivory = "#fffaf0"
gold = "#bc8542"
light = "#ffe1a4"


def ease(v):
    v = max(0, min(1, v))
    return v * v * (3 - 2 * v)


def blank(w, h):
    return Image.new("RGBA", (int(w), int(h)))


def put(g, b, x, y, k=1):
    if k < 0.004:
        return
    if k < 0.999:
        z = b.copy()
        z.putalpha(b.getchannel("A").point(lambda v: round(v * k)))
        b = z
    g.alpha_composite(b, (round(x), round(y)))


def center(g, b, x, y, k=1):
    put(g, b, x - b.width / 2, y - b.height / 2, k)


@lru_cache(256)
def font(f, s):
    return ImageFont.truetype(f, round(s * S))


@lru_cache(520)
def typ(
    s, f, sz, c, heavy=0, edge=None, rim=0, blur=0, shadow="#24160c", alpha=170, dy=2
):
    ft = font(f, sz)
    b = ft.getbbox(s)
    pad = round((heavy + rim + blur * 2.7 + 8) * S)
    w, h = b[2] - b[0] + pad * 2, b[3] - b[1] + pad * 2
    v = blank(w, h)
    d = ImageDraw.Draw(v)
    if edge:
        d.text(
            (pad - b[0], pad - b[1]),
            s,
            font=ft,
            fill=edge,
            stroke_width=round((rim + heavy) * S),
            stroke_fill=edge,
        )
    d.text(
        (pad - b[0], pad - b[1]),
        s,
        font=ft,
        fill=c,
        stroke_width=round(heavy * S),
        stroke_fill=c,
    )
    if blur:
        mask = (
            v.getchannel(3)
            .filter(ImageFilter.GaussianBlur(blur * S))
            .point(lambda v: v * alpha / 255)
        )
        sh = Image.new("RGBA", v.size, shadow)
        sh.putalpha(mask)
        q = blank(w, h)
        put(q, sh, 0, dy * S)
        put(q, v, 0, 0)
        v = q
    return v.resize((round(w / S), round(h / S)), Image.Resampling.LANCZOS)


@lru_cache(70)
def radial(w, h, color, peak):
    y, x = np.ogrid[-1 : 1 : complex(h), -1 : 1 : complex(w)]
    z = np.clip(1 - x * x - y * y, 0, 1)
    g = Image.new("RGBA", (w, h), color)
    g.putalpha(Image.fromarray((z * z * (3 - 2 * z) * peak).astype("uint8")))
    return g


def glow(g, x, y, w, h, c, a, k=1):
    center(g, radial(w, h, c, a), x, y, k)


def stroke(g, x, y, u, v, c, w=2):
    ImageDraw.Draw(g).line((round(x), round(y), round(u), round(v)), c, width=w)


def dot(g, x, y, r, c):
    ImageDraw.Draw(g).ellipse(
        (round(x - r), round(y - r), round(x + r), round(y + r)), c
    )


@lru_cache(30)
def seal(s, w=39, color=red):
    a = blank(2 * w, round(w * 3.48))
    d = ImageDraw.Draw(a)
    d.rounded_rectangle((1, 1, a.width - 2, a.height - 2), radius=8, fill=color)
    d.rounded_rectangle(
        (6, 6, a.width - 7, a.height - 7), radius=6, outline="#ffe5bc", width=2
    )
    for i, ch in enumerate(s):
        center(
            a,
            typ(ch, brush, round(w * 1.56), ivory, 0.4),
            w,
            a.height * (0.29 + 0.42 * i),
        )
    return a.resize((w, round(a.height / 2)), Image.Resampling.LANCZOS)


FONTS = {"brush": brush, "kai": kai, "fang": fang}


@lru_cache(16)
def identity(typeface, side):
    """Align all three lines to the outside margin, without mirroring text."""
    g = blank(378, 188)
    left = side == "left"
    glow(g, 187, 99, 376, 183, "#130e07", 138)
    center(
        g,
        typ("菲一老师", typeface, 42, ivory, 1.2, "#332313", 0.94, 4, "#0e0b08", 225),
        139 if left else 212,
        47,
    )
    center(g, seal("四柱", 23), 240 if left else 312, 47)
    for text, y in (("十年教学经验", 94), ("星图深处四柱签约老师", 129)):
        half = font(sans, 24).getlength(text) / (2 * S)
        center(
            g,
            typ(text, sans, 24, ivory, 0.15, "#23180f", 1, 4, "#120b05", 230),
            55 + half if left else 323 - half,
            y,
        )
    return g


@lru_cache(80)
def caption(s, key, red, face, emphasis="ink", phase=1):
    g = blank(1080, 157)
    # Assemble Chinese and Latin runs at optical centres. The keyword has a larger ink footprint.
    cut = s.rfind(key) if key else -1
    runs = (
        [(s, False)]
        if cut < 0
        else [(s[:cut], False), (key, True), (s[cut + len(key) :], False)]
    )
    sz = min(86, int((TEXT_RIGHT - TEXT_LEFT - 24) / (len(s) + 0.12 * len(key) + 0.2)))
    parts = []
    total = 0
    for st, hi in runs:
        if not st:
            continue
        fontname = brush if hi else face
        h = round(sz * (1.12 if hi else 1))
        if st.isascii() and st.isdigit():
            fontname = "C:/Windows/Fonts/georgiab.ttf"
            h = round(sz * 0.91)
        b = typ(
            st.replace("🔍", "　"),
            fontname,
            h,
            red if hi else ink,
            1.2 if hi else sz * 0.030,
            outline(red) if hi else ivory,
            2.85,
            4,
            "#fff6e5",
            203,
            0,
        )
        advance = font(fontname, h).getlength(st.replace("🔍", "　")) / S
        if "🔍" in st:
            b = b.copy()
            for i, ch in enumerate(st):
                if ch != "🔍":
                    continue
                cx = (
                    (b.width - advance) / 2
                    + font(fontname, h).getlength(st[:i].replace("🔍", "　")) / S
                    + h * 0.42
                )
                cy = b.height / 2 - h * 0.08
                d = ImageDraw.Draw(b)
                for color, weight in ((ivory, 0.15), (red, 0.088)):
                    r = h * 0.28
                    d.line(
                        (cx + 0.18 * h, cy + 0.18 * h, cx + 0.46 * h, cy + 0.46 * h),
                        fill=color,
                        width=round(h * weight),
                    )
                    d.ellipse(
                        (cx - r, cy - r, cx + r, cy + r),
                        outline=color,
                        width=round(h * weight),
                    )
        parts.append((b, advance, hi))
        total += advance
    total += 5 * (len(parts) - 1)
    x = 540 - total / 2
    glow(g, 530, 79, min(1080, round(total + 240)), 154, ivory, 86)
    for b, w, hi in parts:
        if hi and emphasis != "ink":
            from .monthly_lettering import mark

            mark(g, x, w, sz, red, emphasis, phase)
        center(g, b, x + w / 2, 78 - (2 if hi else 0))
        x += w + 5
    return g


@lru_cache(8)
def nav(index, chapters, red):
    width = LINE_RIGHT - LINE_LEFT
    g = blank(width + 48, 96)
    glow(g, g.width // 2, 43, g.width, 96, "#fffdf6", 82)
    step = width / len(chapters)
    for n, (_, label) in enumerate(chapters):
        x = 24 + (n + 0.5) * step
        on = n == index
        center(
            g,
            typ(
                label,
                kai,
                min(47 if on else 41, int((step - 14) / len(label))),
                red if on else "#27302b",
                1.6 if on else 1,
                outline(red) if on else ivory,
                1.8,
                3,
                ivory,
                218,
                0,
            ),
            x,
            41,
        )
    return g


def timeline(g, t, duration, accent):
    """A single time scale for the entire video, independent of chapter boundaries."""
    left, right, y = LINE_LEFT, LINE_RIGHT, LINE_Y
    x = left + (right - left) * min(1, max(0, t / duration))
    stroke(g, left, y, right, y, "#fffbedde", 7)
    stroke(g, left, y, right, y, "#675f56bf", 3)
    stroke(g, left, y, x, y, accent, 4)
    dot(g, x, y, 7, ivory)
    dot(g, x, y, 5, accent)


def navigation_layer(top, t, chapters, duration, red, kind):
    idx = max(i for i, (st, _) in enumerate(chapters) if t >= st)
    if kind == "overview":
        put(top, nav(idx, chapters, red), LINE_LEFT - 24, CHAPTER_Y - 41)
        timeline(top, t, duration, red)
    elif kind != "none":
        from .monthly_lettering import navigation

        a = chapters[idx][0]
        b = chapters[idx + 1][0] if idx + 1 < len(chapters) else duration
        k = min(1, (t - a) / max(0.01, b - a))
        navigation(top, kind, chapters, idx, t - a, b - a, red, k)


def lower(g, t, lines, red, direction, layout, note=None):
    side = layout["side"]
    put(
        g,
        identity(FONTS[direction["titleFont"]], side),
        identity_x(side),
        identity_top(layout, t) - 24 - 1080,
    )
    comp = direction.get("composition", {})
    for a, b, s, key in lines:
        if a <= t < b:
            q = ease((t - a + 0.026) / 0.098) if a > 0 else 1
            if note and note in s:
                key = note
            mode = comp.get("emphasis", "ink")
            args = (s, key, red, FONTS[direction["captionFont"]])
            image = (
                caption(*args)
                if mode == "ink"
                else caption(*args, mode, round(12 * ease((t - a) / 0.34)) / 12)
            )
            put(
                g,
                image,
                0,
                CAPTION_Y - 78 - 1080 + round(5 * (1 - q)),
                0.56 + 0.44 * q,
            )
            break


def fade(t, a, b, r=0.28):
    return ease((t - a) / r) * ease((b - t) / r)


atlas = Image.open(P / "配图.png").convert("RGBA")


@lru_cache(64)
def texture(i, w):
    x = i % 2 * 512
    y = (i // 2) * 512
    z = atlas.crop((x, y, x + 512, y + 512))
    r = z.getchannel(3).point(lambda m: 255 if m > 33 else 0).getbbox()
    z = z.crop(r)
    z = z.resize((w, round(z.height * w / z.width)), Image.Resampling.LANCZOS)
    p = 14
    g = blank(z.width + 2 * p, z.height + 2 * p)
    sh = Image.new("RGBA", z.size, "#312219")
    sh.putalpha(
        z.getchannel(3).filter(ImageFilter.GaussianBlur(4)).point(lambda m: m * 0.29)
    )
    put(g, sh, p + 1, p + 5)
    put(g, z, p, p)
    return g


def sprite(g, i, w, x, y, k):
    center(g, texture(i, w), x, y, k)


@lru_cache(27)
def petal(i):
    z = blank(44, 30)
    d = ImageDraw.Draw(z)
    d.ellipse((4, 9, 38, 24), fill="#fff9e6e0", outline="#f3d9a9cb", width=2)
    d.line((9, 17, 26, 14), fill="#f5c98eaa", width=2)
    return z.rotate(i * 15, Image.Resampling.BICUBIC, expand=True).resize(
        (23, 23), Image.Resampling.LANCZOS
    )


def gradient(w, h, stops):
    cols = np.array(
        [[int(c[1 + i : 3 + i], 16) for i in (0, 2, 4)] + [a] for y, c, a in stops]
    )
    return Image.fromarray(
        np.tile(
            np.stack(
                [np.interp(np.arange(h), [s[0] for s in stops], ch) for ch in cols.T], 1
            ).astype("uint8")[:, None, :],
            (1, w, 1),
        )
    )


@lru_cache(1)
def screen():
    # Keep the open centre, including the moving hairline, clear.
    y, x = np.ogrid[:480, :540]
    X = x * 2
    Y = y * 2
    margin = np.clip((np.maximum(188 - X, X - 868) - 0.103 * (Y - 530)) / 135, 0, 1)
    mid = np.clip((500 - Y) / 134, 0, 1)
    m = np.maximum(margin, mid) * np.clip((940 - Y) / 255, 0, 1)
    return Image.fromarray((255 * m * m * (3 - 2 * m)).astype("uint8"))


def branch_leaf(d, x, y, r, ang, col):
    points = []
    for flip in (1, -1):
        for i in range(12):
            u = i / 11 if flip == 1 else 1 - i / 11
            a = u * r
            b = (0.18 * u * u + 0.093 * flip * sin(pi * u) ** 0.8) * r
            points.append(
                (x + a * cos(ang) - b * sin(ang), y + a * sin(ang) + b * cos(ang))
            )
    d.polygon(points, fill=col)


def grove(im, cx, cy, k, t, flip, color):
    d = ImageDraw.Draw(im)
    rng = random.Random(28 + flip)

    def node(x, y, angle, L, dn, seed):
        angle += 0.09 * sin(t * 0.95 + x * 0.006 + seed) + 0.03 * sin(
            t * 2.14 + y * 0.04
        )
        curve = 0.27 * cos(seed * 1.5)
        for j in range(1, 10):
            u = j / 9
            ang = angle + curve * u
            x1 = x + L / 9 * cos(ang) * flip
            y1 = y + L / 9 * sin(ang)
            d.line(
                (x, y, x1, y1),
                fill=color,
                width=max(1, round(k * (dn + 1) * (1.65 - u * 0.47))),
            )
            x, y = x1, y1
            if dn and j in (3, 6, 9):
                w = (-1 if j == 3 else 1) if j != 9 else -0.17
                node(
                    x,
                    y,
                    ang + w * rng.uniform(0.4, 0.86),
                    L * rng.uniform(0.48, 0.77),
                    dn - 1,
                    seed + j * 0.32,
                )
            if not dn and j in (3, 6, 9):
                a = ang + rng.uniform(-0.85, 0.57) + 0.16 * sin(t * 1.28 + seed)
                branch_leaf(
                    d, x, y, k * (rng.uniform(38, 73)), a if flip > 0 else pi - a, color
                )

    node(cx, cy, 0.3, 127 * k, 2, 0)


@lru_cache(1)
def tint():
    return gradient(
        540,
        480,
        [
            (0, "#365c52", 86),
            (92, "#749583", 55),
            (180, "#f8dca5", 36),
            (339, "#f2d69c", 13),
            (479, "#437464", 0),
        ],
    )


@lru_cache(1)
def shafts():
    im = blank(1100, 480)
    d = ImageDraw.Draw(im)
    for j, w, k in [
        (0, 92, 65),
        (108, 13, 42),
        (202, 32, 58),
        (282, 110, 86),
        (429, 33, 47),
        (491, 8, 61),
        (586, 125, 70),
        (785, 82, 63),
    ]:
        d.polygon(
            [(j + 198, 0), (j + 198 + w, 0), (j - 65 + w, 480), (j - 123, 480)], fill=k
        )
    al = im.getchannel("R").filter(ImageFilter.GaussianBlur(13))
    b = Image.new("RGBA", im.size, "#fff0c2")
    b.putalpha(al)
    return b


def curtain(t):
    a = tint().copy()
    offset = int(238 + 94 * sin(0.39 * t - 0.1) + 53 * sin(0.17 * t + 1.3))
    z = shafts().crop((offset, 0, offset + 540, 480))
    put(a, z, 0, 0)
    shadow = blank(540, 480)
    grove(shadow, -75, 33, 1.15, t, 1, (54, 81, 64, 92))
    grove(shadow, 573, -6, 1.13, t + 0.9, -1, (37, 78, 67, 78))
    grove(shadow, 573, 185, 0.73, t + 2.1, -1, (29, 68, 48, 83))
    shadow = shadow.filter(ImageFilter.GaussianBlur(4.3))
    put(a, shadow, 0, 0)
    glow(
        a,
        round(182 + 114 * cos(t * 0.32)),
        round(124 + 61 * sin(0.41 * t)),
        440,
        365,
        "#ffe9bf",
        72,
    )
    a.putalpha(ImageChops.multiply(a.getchannel(3), screen()))
    return a.resize((1080, 960), Image.Resampling.BILINEAR)


def drift(g, t):
    # Two depths of petals. Their trajectories turn away from the centre before reaching the hair.
    for j in range(19):
        p = (t * (0.086 + 0.018 * (j % 4)) + j * 0.61803) % 1
        v = sin(pi * p) ** 0.8
        edge = j % 2
        x = 42 + ((j * 79) % 266) + 88 * sin(p * 4.1 + j * 1.32) - p * 133
        if edge:
            x = 1080 - x
        y = -30 + p * (623 + (j % 4) * 95)
        v *= max(ease((465 - y) / 120), ease((max(155 - x, x - 895)) / 91))
        if v < 0.02:
            continue
        if j % 3:
            r = 4 if j % 4 == 2 else 2
            glow(g, x, y, 32, 32, "#fff5cd", 129, v)
            dot(
                g,
                x,
                y,
                r,
                "#ffefbd" + f"{int((93 + 82 * sin(j + 2 * t) ** 2) * v):02x}",
            )
        else:
            radius = 11 + (j % 3) * 2
            u = 4 * p * pi + j
            d = ImageDraw.Draw(g)
            branch_leaf(d, x, y, radius * 1.81, u, "#fff2cd" + f"{int(211 * v):02x}")


def stream(g, y, t, k=1, top=False):
    # Two thin paths of warm foil move independently of the lettering.
    for j in range(4):
        pts = []
        for x in range(-10, 1091, 5):
            q = x / 1080
            v = (
                28 * sin(6.7 * q + t * 0.45 + j * 0.17)
                + 14 * sin(13 * q - t * 0.74 + j * 0.09)
                + 5 * j
            ) * (0.6 if top else 1)
            pts.append((x, y + v))
        ImageDraw.Draw(g).line(
            pts,
            fill=["#9e652e", "#ffe7b0", "#ce9844", "#f8dc93"][j]
            + f"{round([94, 167, 120, 97][j] * k):02x}",
            width=2 if j == 1 else 1,
        )


def petalside(g, t, chapters):
    for i, (start, _) in enumerate(chapters):
        f = fade(t, start - 1, start + 5.9, 0.85)
        if f < 0.01:
            continue
        j = i % 2
        center(
            g,
            flipflower(362, j),
            (36 if j else 1040) + (-1 if j else 1) * (1 - f) * 75 + 5 * cos(t * 0.73),
            91 + 9 * sin(0.95 * t),
            f * 0.95,
        )


@lru_cache(16)
def flipflower(w, j):
    z = texture(1, w)
    return ImageOps.mirror(z) if j else z


def bird(g, x, y, w, phase, k):
    # Sickle-shaped ink swallows, wing joints pivot independently of the tail.
    d = ImageDraw.Draw(g)
    c = "#203c36" + f"{int(k * 211):02x}"

    def polygon(points):
        d.polygon([(x + w * a, y + w * b) for a, b in points], fill=c)

    bend = sin(phase)
    e = cos(phase)
    polygon(
        [
            (-0.61, 0.04),
            (-0.24, -0.02),
            (0.15, -0.06),
            (0.31, -0.04),
            (0.4, 0.01),
            (0.24, 0.04),
            (-0.21, 0.04),
            (-0.53, 0.16),
            (-0.34, 0.035),
        ]
    )
    for j in [-1, 1]:
        a = -0.17 + 0.17 * bend + 0.1 * j
        b = -0.06 + 0.46 * bend + 0.04 * e
        polygon(
            [
                (0.09, 0),
                (0.1 + j * 0.12, a),
                (-0.11 + 0.44 * j, b - 0.02),
                (-0.014 + 0.224 * j, a * 0.67),
                (-0.18, 0.04),
            ]
        )


def flight(g, t, span):
    for i in range(3):
        u = (t - i * span * 0.055) / (span * 0.88)
        if 0 < u < 1:
            x = -50 + 1190 * u
            y = 186 + 61 * sin(u * 5 + i * 0.15) + i * 41 + 10 * sin(t * 3 + i)
            bird(
                g,
                x,
                y,
                54 - i * 9,
                t * (7.1 + i * 0.29) + i,
                ease(u * 6) * ease((1 - u) * 6),
            )


hills = (
    Image.open(P / "青绿山水.png")
    .convert("RGBA")
    .resize((1212, 404), Image.Resampling.LANCZOS)
)


def mist(w, h, seed):
    d = blank(w, h)
    r = random.Random(seed)
    for i in range(15):
        x = r.uniform(0.24, 0.76) * w
        y = r.uniform(0.34, 0.66) * h
        a = r.choice([0.28, 0.43, 0.46])
        glow(d, x, y, int(a * w), int(0.64 * h), "#fff6da", r.randint(39, 77))
    return d


fog1 = mist(570, 64, 9)
fog2 = mist(715, 87, 3)
lakecolor = gradient(
    1080,
    139,
    [
        (0, "#b8b595", 0),
        (30, "#afaf89", 142),
        (58, "#7c9c88", 255),
        (92, "#3e796f", 255),
        (138, "#174c4c", 255),
    ],
)
rng = random.Random(5901)
rippledata = [
    (
        rng.uniform(-80, 1130),
        rng.uniform(0, 1),
        rng.uniform(0.6, 2.2),
        rng.uniform(1, 6.28),
        rng.uniform(6, 78),
    )
    for j in range(230)
]


@lru_cache(1)
def littlebranch():
    # Lower left, out of focus, closer to the lens than the little boat.
    return (
        ImageOps.flip(texture(1, 414))
        .transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        .filter(ImageFilter.GaussianBlur(2.1))
    )


def current(g, t):
    d = ImageDraw.Draw(g)
    for x, p, s, phase, length in rippledata:
        v = phase + t * s
        y = 711 + p**1.55 * 129 + 1.3 * sin(v)
        extent = length * (0.25 + p * 0.7) * (0.57 + 0.38 * sin(v + 0.6))
        x = x + 12 * sin(v * 0.56) + p * 11 * cos(v * 0.87)
        a = int((0.5 + 0.49 * cos(v + 0.52)) * min(1, abs(y - 707) / 50) * 144)
        col = ("#fff0b5" if phase < 4.72 else "#155457") + f"{a:02x}"
        d.line(
            [
                (x - extent * 0.5, y),
                (x, y + 0.72 * cos(v)),
                (x + extent * 0.5, y - 0.42 * sin(v)),
            ],
            fill=col,
            width=2 if p > 0.55 else 1,
        )
    for i in range(3):
        pts = []
        for x in range(-15, 1098, 7):
            y = (
                798
                + 17 * sin(0.007 * x + 1.04 * t + i * 0.21)
                + 6 * cos(0.014 * x - 0.8 * t)
                + 5 * i
            )
            pts.append((x, y))
        d.line(
            pts,
            fill=["#f3dda6c7", "#c4ac6f78", "#ffd791a6"][i],
            width=2 if i == 0 else 1,
        )


def movement(g, t, x, y, w, k, idx):
    # Boat or mandarin ducks. The light catch and the wake follow their hull.
    if k <= 0:
        return
    y += 2.8 * sin(t * 2.13) + 1.6 * sin(t * 1.17)
    glow(g, x, y + 4, int(w * 1.53), 31, "#19382f", 161, k)
    for j in range(3):
        u = (t * 0.66 + j / 3) % 1
        w1 = (0.47 + u * 0.33) * w
        ImageDraw.Draw(g).arc(
            (x - w1, y - 5 - u * 9, x + w1, y + 5 + u * 9),
            8,
            171,
            fill="#ffedba" + f"{int((1 - u) * 184 * k):02x}",
            width=2,
        )
    b = texture(idx, w)
    center(g, b, x, y - b.height * (0.27 if idx == 5 else 0.275), k)


def mountains(g, t):
    u = t
    # Horizon y=1804. Contrast rolls off in the mist below the active chapter.
    x = -66 + 53 * sin(0.103 * u - 0.88)
    put(g, hills, x, 337)
    put(g, fog2, -247 + 219 * sin(0.27 * u), 547, 0.8)
    put(g, fog1, 655 + 148 * cos(0.33 * u), 582, 0.84)
    put(g, fog2, 171 + 233 * sin(0.19 * u), 632, 0.6)


def water(g, u):
    put(g, lakecolor, 0, 701)
    current(g, u)

    # A few trails in front of the boat.
    for j in range(2):
        pts = [
            (
                i,
                826
                + 12 * j
                + 14 * sin(i * 0.006 + u * 0.91 + j * 0.7)
                + 8 * sin(i * 0.011 - u * 1.03),
            )
            for i in range(-8, 1094, 6)
        ]
        ImageDraw.Draw(g).line(pts, fill=["#062f3876", "#efd69384"][j], width=3)


def sprigs(g, u):
    # Foreground sprays drift in and out at chapter turns.
    amt = (0.5 + 0.5 * cos(u * 0.32)) ** 1.4
    center(g, littlebranch(), -29 + 65 * amt, 871 - 48 * amt + 8 * cos(u * 0.88), 0.93)
    for j in range(4):
        q = (u * 0.153 + j * 0.28) % 1
        center(
            g,
            petal(int((q * 2.2 + j) * 12) % 24),
            1035 - q * 169 + 41 * cos(q * 5 + j),
            593 + q * 220,
            0.86 * sin(pi * q),
        )


@lru_cache(2)
def sun(r):
    n = 2 * r
    y, x = np.mgrid[-1 : 1 : complex(n), -1 : 1 : complex(n)]
    rng = np.random.default_rng(371)
    sig = 0.5 * (y + 1)
    col = np.stack(
        [235 + 17 * sig, 153 + 66 * sig, 64 + 101 * sig], axis=-1
    ) + rng.normal(0, 4.5, (n, n, 1))
    a = np.clip((1 - x * x - y * y + rng.normal(0, 0.01, (n, n))) * 55, 0, 1) * (
        178 - 104 * sig
    )
    return Image.fromarray(np.dstack((np.clip(col, 0, 255), a)).astype("uint8"))


def brushline(g, x, y, w, k, col=red, theta=0):
    if k < 0.01:
        return
    d = ImageDraw.Draw(g)
    for i in range(6):
        pts = [
            (x + q * w / 100, y + i * 0.92 - 6 * sin(q * 0.027 + i * 0.07 + theta))
            for q in range(i * 2, 101 - i)
        ]
        d.line(pts, fill=col + f"{int((160 - i * 16) * k):02x}", width=1)


def topcall(g, s, x, y, size, k, bold=False, c=ink):
    if k < 0.002:
        return
    b = typ(
        s,
        brush if bold else fang,
        size,
        c,
        0.9 if bold else 1.6,
        outline(c),
        1.55,
        6,
        "#fff7e7",
        215,
        0,
    )
    center(g, b, x, y + 8 * (1 - k), k)


def hero(g, t, plan):
    title = plan["title"]
    end = plan["introMs"] / 1000
    k = fade(t + 0.29, 0, end + 0.29, 0.48)
    if not k:
        return
    direction = plan["direction"]
    mode = direction["entry"]
    face = FONTS[direction["titleFont"]]
    for i, (c, glyph) in enumerate(zip(title, title_glyphs(direction))):
        x, y, size, delay = glyph
        delay /= 1000
        v = ease((t + 0.19 - delay) / min(0.46, end * 0.38))
        if mode == "unfold":
            x = 540 + (x - 540) * (0.72 + 0.28 * v)
        elif mode == "sweep":
            x = max(TEXT_LEFT + size / 2, x - 56 * (1 - v))
        b = typ(
            c,
            face,
            size,
            plan["accent"] if i < 2 else ink,
            0.78,
            outline(plan["accent"]) if i < 2 else "#fff5d5",
            1.85,
            7,
            "#fff9e3",
            219,
            2,
        )
        center(
            g,
            b,
            x,
            min(TITLE_BOTTOM - size / 2, y + (40 * (1 - v) if mode == "rise" else 0)),
            k * v,
        )


@lru_cache(24)
def illustration(path, width):
    with Image.open(path) as original:
        im = original.convert("RGBA")
    return ImageOps.contain(im, (width, max(320, width)), Image.Resampling.LANCZOS)


def draw_custom(canvas, layer, progress, files):
    # Director coordinates are local to the free space above the head or below the captions.
    pts = layer["points"]
    width = layer["width"]
    if layer["kind"] == "curve":
        line = []
        for i in range(81):
            u = i * progress / 80
            weights = ((1 - u) ** 3, 3 * (1 - u) ** 2 * u, 3 * (1 - u) * u * u, u**3)
            line.append(
                tuple(sum(w * p[k] for w, p in zip(weights, pts)) for k in (0, 1))
            )
        ImageDraw.Draw(canvas).line(
            line, fill=layer["color"], width=width, joint="curve"
        )
    else:
        x, y = [a + (b - a) * progress for a, b in zip(*pts)]
        center(canvas, illustration(files[layer["kind"]], width), x, y)


def paint_layers(top, base, t, plan, chapters):
    for layer in plan["direction"]["layers"]:
        a, b = layer["startMs"] / 1000, layer["endMs"] / 1000
        if not a <= t < b:
            continue
        local = t - a
        progress = local / (b - a)
        alpha = layer["opacity"] * plan["atmosphere"]
        ramp = min(0.55, (b - a) * 0.25)
        if a > 0:
            alpha *= ease(local / ramp)
        if layer["endMs"] < plan["durationMs"]:
            alpha *= ease((b - t) / ramp)
        kind = layer["kind"]
        bottom = (
            kind in {"hills", "water", "boat", "ducks", "sprigs", "folio"}
            or layer.get("zone") == "bottom"
        )
        dest = base if bottom else top
        if "zone" in layer:
            # Clip freeform art away from the face, ID, subtitles and chapter row.
            canvas = blank(1080, 300 if bottom else min(450, plan["topY"] + 147))
            draw_custom(canvas, layer, ease(progress), plan.get("_art", {}))
            put(dest, canvas, 0, 540 if bottom else 0, alpha)
            continue
        g = blank(*dest.size)
        if kind == "folio":
            from .monthly_lettering import foot

            put(g, foot(), 0, 543 + 5 * sin(local * 0.98))
        elif kind in ("sunlight", "twig"):
            from .monthly_lettering import atmosphere

            atmosphere(g, kind, local)
        elif kind == "wash":
            glow(g, 531, plan["topY"], 1180, 392, "#fff0c9", 174)
        elif kind == "bamboo":
            g = curtain(local)
        elif kind == "petals":
            drift(g, local)
        elif kind == "blossom":
            petalside(
                g,
                local,
                [(0, "")] + [(st - a, name) for st, name in chapters if a < st < b],
            )
        elif kind == "birds":
            flight(g, local, b - a)
        elif kind == "sun":
            center(g, sun(144), 252, plan["topY"] - 14)
        elif kind == "foil":
            stream(g, plan["topY"] + 120, local, 1, True)
        elif kind == "seal":
            center(
                g, seal("月运", 50), TEXT_RIGHT - 26, max(TITLE_TOP + 56, plan["topY"])
            )
        elif kind == "hills":
            mountains(g, local)
        elif kind == "water":
            water(g, local)
        elif kind == "sprigs":
            sprigs(g, local)
        elif kind in {"ducks", "boat"}:
            ducks = kind == "ducks"
            movement(
                g,
                local,
                120 + 840 * progress,
                780 + 7 * sin(0.51 * local),
                262 if ducks else 159,
                1,
                4 if ducks else 5,
            )
        put(dest, g, 0, 0, alpha)


def scene(t, plan, chapters, lines):
    from .monthly_stage import all_tracks, compose

    staged = any(all_tracks(plan))
    top = blank(1080, 1080 if staged else 960)
    base = blank(1080, 840)
    paint_layers(top, base, t, plan, chapters)
    if staged:
        active = list(plan["direction"].get("stage", []))
        for e in plan["events"]:
            if e["startMs"] <= t * 1000 < e["endMs"]:
                active.extend(e.get("stage", []))
        if active:
            frame = compose(plan, t, active)
            top.alpha_composite(frame.crop((0, 0, 1080, 1080)))
            base.alpha_composite(frame.crop((0, 1080, 1080, 1920)))
    comp = plan["direction"].get("composition", {})
    if comp.get("opening") == "paper":
        from .monthly_lettering import title_paper

        title_paper(top, t, plan)
    if comp.get("opening") != "none":
        hero(top, t, plan)
    note = None
    for event in plan["events"]:
        a, b = event["startMs"] / 1000, event["endMs"] / 1000
        if not a <= t < b or "stage" in event:
            continue
        k = fade(t, a, b, min(0.37, (b - a) / 3))
        if "story" in event:
            from .monthly_moves import draw

            draw(top, event, t, plan["topY"], k, plan["accent"])
            continue
        if event.get("mode") == "caption":
            note = event["label"]
            continue
        if "mode" in event:
            from .monthly_lettering import annotation

            annotation(top, t - a, k, event, plan["accent"])
            continue
        y = max(TITLE_TOP + 64, plan["topY"])
        kind = event["motif"]
        right = event["side"] == "right"
        if kind.endswith(".png"):
            im = illustration(plan["_art"][kind], round(208 * event["scale"]))
            center(top, im, 838 if right else 242, y - 15 * (1 - k) + 5 * sin(2 * t), k)
        elif kind != "ink":
            w = round(202 * event["scale"])
            sprite(
                top,
                ("jade", "plum", "balance", "contract", "pair", "boat").index(kind),
                w,
                (838 if right else 242) + 9 * cos((t - a) * 1.8),
                y - 15 * (1 - k) + 5 * sin(2 * t),
                k,
            )
        x = 540 if kind == "ink" else (410 if right else 670)
        label = event["label"]
        width = min(600 if kind != "ink" else 835, 112 * len(label))
        topcall(top, label, x, y, width // len(label), k, True, plan["accent"])
        brushline(
            top,
            x - width * 0.48,
            y + 64,
            width * 0.96 * ease((t - a) / 0.44),
            k,
            plan["accent"],
        )
    navigation_layer(
        top,
        t,
        chapters,
        plan["durationMs"] / 1000,
        plan["accent"],
        comp.get("navigation", "overview"),
    )
    lower(
        base,
        t,
        lines,
        plan["accent"],
        plan["direction"],
        plan.get("_layout", {"side": "right", "idY": [1196]}),
        note,
    )
    return top, base
