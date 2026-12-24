"""Composable type, paper, margin marks and ambient foreground for monthly videos."""

from functools import lru_cache
from math import cos, pi, sin

import numpy as np
from PIL import Image, ImageDraw

from . import monthly_art as a
from .monthly_direction import (
    CHAPTER_Y,
    TEXT_LEFT,
    TEXT_RIGHT,
    TITLE_BOTTOM,
    TITLE_TOP,
    title_glyphs,
)

vermillion = "#a83621"


@lru_cache(24)
def leaf(w, h):
    # Deckled edges and laid paper fibres, stable for the life of the shot.
    rng = np.random.default_rng(76)
    y, x = np.ogrid[:h, :w]
    base = (
        rng.normal(0, 4, (h, w)) + rng.normal(0, 1.9, (1, w)) + rng.normal(0, 1, (h, 1))
    )
    edge = np.minimum(np.minimum(y, h - 1 - y), np.minimum(x, w - 1 - x))
    alpha = np.clip((edge + base * 0.44 - 1) * 0.31, 0, 1) * 237
    p = Image.fromarray(
        np.stack(
            [np.clip(q + base, 0, 255) for q in (248, 236, 204)] + [alpha], axis=-1
        ).astype("uint8")
    )
    d = ImageDraw.Draw(p)
    for n in (11, 17):
        d.rectangle(
            (n, n, w - n, h - n), outline="#8065439b", width=2 if n == 11 else 1
        )
    for xx in range(w - 36, 28, -53):
        d.line((xx, 20, xx, h - 19), fill="#aa825327", width=1)
    return p


def ring(g, x, y, w, h, k):
    if k <= 0:
        return
    d = ImageDraw.Draw(g)
    for i in range(3):
        pts = []
        for j in range(1 + int(k * 115)):
            r = j * 0.061 + 0.48 + i * 0.09
            pts.append(
                (
                    x + (0.5 * w + i) * cos(r) + 4 * sin(r * 3),
                    y
                    + (0.5 * h + i) * sin(r)
                    - 0.049 * w * cos(r)
                    + 1.8 * cos(5 * r + i),
                )
            )
        if len(pts) > 1:
            d.line(
                pts,
                fill=vermillion + ("c8" if i == 0 else "83"),
                width=4 if i == 0 else 2,
                joint="curve",
            )


def mark(g, x, w, sz, accent, mode, k):
    if mode == "circle":
        ring(g, x + w / 2, 76, w + 19, 1.17 * sz, k)
    elif mode == "line":
        a.brushline(g, x, 79 + sz * 0.56, w * k, k, vermillion)
    else:
        a.glow(g, x + w / 2, 80, int(w + 110), 138, "#c0edff", 205, 0.52 + 0.48 * k)


def title_paper(g, t, p):
    end = p["introMs"] / 1000
    if t > end:
        return
    glyphs = title_glyphs(p["direction"])
    l = max(6, int(min(x - z / 2 for x, y, z, _ in glyphs)) - 55)
    r = min(1073, int(max(x + z / 2 for x, y, z, _ in glyphs)) + 55)
    sheet = leaf(r - l, 430).copy()
    a.center(sheet, a.seal("月运", 35), max(34, TEXT_LEFT + 18 - l), 356)
    alpha = a.fade(t + 0.23, 0, end + 0.23, 0.44)
    offset = 1 if (l + r) / 2 < 540 else -1
    shade = a.blank(1080, 454)
    for i in (0, 1):
        a.grove(
            shade,
            1090 if offset == 1 else -10,
            75 + 128 * i,
            1.42 - 0.39 * i,
            t,
            -offset,
            ("#294663ad", "#33555a6b")[i],
        )
    a.put(g, shade, 0, 0, alpha)
    a.put(g, sheet, l, 23 - 50 * (1 - alpha), alpha)


def navigation(g, kind, chapters, idx, age, span, accent, progress):
    row = CHAPTER_Y
    if kind == "index":
        # A running folio number and chapter, with a short vermilion reading mark.
        word = chapters[idx][1]
        x = 540 - len(word) * 24
        a.center(g, a.seal("卷" + "一二三四五"[idx], 35), x - 28, row)
        a.center(
            g,
            a.typ(word, a.kai, 49, accent, 1.5, a.ivory, 2.3, 3, a.ivory, 190),
            565,
            row,
        )
        a.brushline(g, x + 24, row + 31, len(word) * 48 * progress, 0.91, vermillion)
        return
    alpha = (
        1 if kind == "current" else a.fade(age + 0.08, 0, min(3.3, span) + 0.08, 0.46)
    )
    if not alpha:
        return
    label = chapters[idx][1]
    a.center(
        g,
        a.typ(label, a.kai, 48, accent, 1.3, a.ivory, 2, 4, a.ivory, 212),
        540,
        row,
        alpha,
    )
    for s in (-1, 1):
        x = 540 + s * (len(label) * 24 + 25)
        a.brushline(g, x if s > 0 else x - 84, row + 2, 84, alpha * 0.64, accent)


def annotation(g, t, alpha, e, accent):
    x, y, w, h = e["box"]
    w = min(w, TEXT_RIGHT - TEXT_LEFT)
    h = min(h, TITLE_BOTTOM - TITLE_TOP)
    x = max(TEXT_LEFT, min(x, TEXT_RIGHT - w))
    y = max(TITLE_TOP, min(y, TITLE_BOTTOM - h))
    label = e["label"]
    mode = e["mode"]
    if mode == "column":
        b = leaf(w, h).copy()
        n = len(label)
        ncol = 1 if n <= 4 else 2
        cut = (n + 1) // 2 if ncol == 2 else n
        fs = min(105, int((h - 60) / cut), int((w - 65) / ncol))
        for j, ch in enumerate(label):
            col = j // cut
            rows = min(cut, n - col * cut)
            cx = w / 2 + 12 + ((ncol - 1) / 2 - col) * fs * 1.13
            cy = h / 2 + (j % cut - (rows - 1) / 2) * fs
            a.center(
                b,
                a.typ(ch, a.brush, fs, accent if col == 0 else a.ink, 0.8),
                cx,
                cy,
                a.ease((t - 0.074 * j) / 0.24),
            )
        a.center(b, a.seal("批注", 29), 41, h - 62)
        a.brushline(b, 31, 34, 36, 0.94, vermillion)
        if ncol == 1:
            ring(
                b,
                w / 2 + 12,
                h / 2 + (n - min(n, 2)) * fs * 0.5,
                fs * 1.22,
                fs * (min(n, 2) + 0.12),
                a.ease((t - 0.39) / 0.54),
            )
        else:
            for i in range(cut):
                a.dot(
                    b,
                    w / 2 + fs * 1.16,
                    h / 2 + (i - (cut - 1) * 0.5) * fs,
                    4,
                    vermillion,
                )
        a.put(g, b, x, y - 22 * (1 - alpha), alpha)
    elif mode == "phrase":
        fs = min(int(104 * e["scale"]), int(w / len(label)), h - 8)
        step = min((w - fs) / max(1, len(label) - 1), fs * 1.36)
        for i, ch in enumerate(label):
            k = a.ease((t - i * 0.09) / 0.52)
            xx = x + w / 2 + (i - (len(label) - 1) * 0.5) * step
            a.center(
                g,
                a.typ(ch, a.kai, fs, accent, 1.2, a.ivory, 1.8, 8, a.ivory, 242),
                xx,
                y + h / 2 + 12 * (1 - k),
                alpha * k,
            )
    elif mode == "focus":
        # One large character, with the rest of the thought set as a smaller inscription.
        z = min(h - 22, int(196 * e["scale"]), w // 2)
        cx = x + w * 0.5
        a.glow(g, cx, y + h / 2, w + 90, h + 55, "#fffef3", 148, alpha)
        a.center(
            g,
            a.typ(label[0], a.brush, z, accent, 0.8, a.ivory, 1.5, 7, a.ivory, 196),
            cx,
            y + z * 0.53,
            alpha,
        )
        if len(label) > 1:
            fs = min(59, w // (len(label) - 1), max(32, h - z - 6))
            a.center(
                g,
                a.typ(label[1:], a.kai, fs, a.ink, 1, a.ivory, 1.8, 4, a.ivory, 203),
                cx,
                y + h - fs * 0.63,
                alpha * a.ease((t - 0.22) / 0.45),
            )


@lru_cache(18)
def bloom(size, rot):
    b = a.blank(2 * size, 2 * size)
    d = ImageDraw.Draw(b)
    for j in range(5):
        theta = j * 2 * pi / 5 + rot
        pts = []
        for i in range(40):
            f = i * 2 * pi / 40
            u = (0.45 + 0.41 * cos(f)) * size
            v = sin(f) * (0.26 + 0.09 * cos(f)) * size
            pts.append(
                (
                    size + u * cos(theta) - v * sin(theta),
                    size + u * sin(theta) + v * cos(theta),
                )
            )
        d.polygon(
            pts,
            fill=("#fffef5e9", "#f2f5ece2", "#fff7ddfa")[j % 3],
            outline="#c3b89a9a",
        )
    for j in range(11):
        f = 2 * pi * j / 11
        u = size * 0.24 * cos(f)
        v = size * 0.24 * sin(f)
        d.line((size, size, size + u, size + v), fill="#a37636ac", width=1)
        a.dot(b, size + u, size + v, 1.7, "#c09243")
    return b


def atmosphere(g, kind, t):
    if kind == "sunlight":
        a.glow(g, 202 + 78 * sin(t * 0.4), 141, 960, 825, "#fff1cc", 161)
        for i in range(13):
            u = (0.013 * t + 0.271 * i) % 1
            x = 54 + (i * 203) % 995 + 32 * cos(t * 0.6 + i)
            y = 15 + u * 452
            s = 11 + (i % 5) * 10
            a.glow(
                g,
                x,
                y,
                s,
                s,
                "#ffffdd",
                136,
                sin(pi * u) ** 2 * (0.6 + 0.4 * sin(t + i)),
            )
        return
    d = ImageDraw.Draw(g)
    # Stems flex from fixed roots. The twig ends and open blooms share each joint.
    for i, (x0, y0, dx, dy, r) in enumerate(
        [(-18, 50, 418, 207, 9), (-13, 202, 237, 203, 6), (-17, 91, 321, -42, 5)]
    ):

        def xy(u, x0=x0, y0=y0, dx=dx, dy=dy, i=i):
            return (
                x0 + dx * u + 7 * u * u * sin(0.8 * t + i),
                y0
                + dy * u
                + 29 * sin(u * 4.6 + i)
                + 9 * u * u * cos(1.02 * t + i)
                - 9 * sin(u * 11),
            )

        for j in range(44):
            d.line(
                [xy(j / 44), xy((j + 1) / 44)],
                fill="#3b514ae8",
                width=max(1, round(r * (1 - j / 52))),
            )
        for j in range(1, 9):
            x, y = xy(j / 8)
            ang = (
                (-1 if j % 2 else 1) * (0.7 + 0.21 * sin(j))
                + i * 0.18
                + 0.08 * sin(t * 1.1 + j * 0.67)
            )
            length = 36 + 17 * sin(j * 2.47)
            xx = x + length * cos(ang)
            yy = y + length * sin(ang)
            d.line((x, y, xx, yy), fill="#4f5b46d4", width=2)
            a.branch_leaf(
                d,
                xx,
                yy,
                53 + 16 * sin(j + i),
                ang - 0.36,
                ("#487160b3", "#5e7750ba", "#2c5d53dc")[j % 3],
            )
            if j % 3 != 0:
                a.center(g, bloom(18 + ((i + 3 * j) % 5) * 4, j % 3), xx, yy)
            else:
                a.dot(g, x, y, 6, "#f7efd6")
    for i in range(4):
        u = (t * 0.093 + i * 0.37) % 1
        x = 40 + (i * 83) % 260 + 51 * sin(6 * u + i)
        y = 125 + u * 350
        a.center(g, bloom(8 + i % 3, 1), x, y, 0.72 * sin(pi * u))


@lru_cache(1)
def foot():
    # Two overlapping leaves, with most of the sheet falling outside the frame.
    out = a.blank(1080, 320)
    for angle, x, y in [(8, 160, 269), (-7, 800, 254)]:
        b = leaf(846, 289).copy()
        d = ImageDraw.Draw(b)
        wash = a.blank(801, 232)
        a.grove(wash, 4, 22, 1.24, 2, 1, "#314958aa")
        a.grove(wash, 826, 43, 1.03, 1, -1, "#40595c85")
        a.grove(wash, 745, 139, 0.95, 3, -1, "#34505043")
        a.put(b, wash, 22, 32)
        a.center(b, a.seal("月读", 36), 471, 118, 0.8)
        for j in range(8):
            xx = 50 + 94 * j
            d.ellipse((xx - 5, 17, xx + 5, 27), fill="#3a3d37")
            d.line((xx, 2, xx, 22, xx + 94, 22), fill="#314968", width=4)
        a.center(
            out, b.rotate(angle, expand=True, resample=Image.Resampling.BICUBIC), x, y
        )
    return out
