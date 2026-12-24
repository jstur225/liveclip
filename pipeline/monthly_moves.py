"""Transparent, text-free ink vignettes. Progress is driven by the spoken cue."""

from math import cos, pi, sin

from PIL import Image, ImageDraw, ImageFilter

from .monthly_art import blank, ease

INK, RICE, GOLD, RED = "#253940", "#fff1ce", "#ddab57", "#ae3824"


def vignette(kind, u, accent):
    # Draw at double resolution. Local coordinates are 360 x 240.
    canvas = blank(720, 480)
    d = ImageDraw.Draw(canvas)
    p = ease(u)

    def box(*coords):
        return tuple(round(2 * c) for c in coords)

    def line(points, col=INK, width=3):
        d.line([box(*q) for q in points], fill=col, width=2 * width, joint="curve")

    def oval(x, y, w, h, col, edge=None):
        d.ellipse(box(x - w, y - h, x + w, y + h), fill=col, outline=edge, width=4)

    def poly(points, col, edge=INK):
        d.polygon([box(*q) for q in points], fill=col)
        if edge:
            line(points + [points[0]], edge, 2)

    def coin(x, y):
        oval(x, y, 19, 19, GOLD, "#784822")
        oval(x, y, 15, 15, None, RICE)
        d.rectangle(box(x - 5, y - 5, x + 5, y + 5), fill=INK, outline=RICE, width=2)

    if kind == "study":
        reach = 28 + 102 * ease(u * 1.6)
        a, b = 180 - reach, 180 + reach
        d.rectangle(box(a, 47, b, 194), fill=RICE, outline=INK, width=5)
        d.rectangle(box(a + 6, 55, b - 6, 186), outline=GOLD, width=3)
        for x in (a, b):
            d.rounded_rectangle(
                box(x - 9, 32, x + 9, 210),
                radius=7,
                fill="#8d4825",
                outline=INK,
                width=4,
            )
            line([(x - 3, 43), (x - 3, 198)], GOLD)
            for y in (41, 197):
                line([(x - 8, y), (x + 8, y)], RICE, 4)
        for j in range(-4, 5):
            x = 180 + 23 * j
            if abs(23 * j) > reach - 22:
                continue
            for i in range(5 + (j % 3)):
                y = 69 + 15 * i
                # Abstract brushwork, varied per column, without fake legible copy.
                r = (j * 7 + i * i + 2 * i) % 5
                line([(x - 5, y + 2), (x + 3 + r, y + 1)], accent, 2)
                if r != 1:
                    line([(x + r - 3, y), (x - r + 1, y + 8)], INK, 2)
                if r in (0, 1, 3):
                    line([(x - 4, y + 7), (x + 5 - r, y + 6)], INK, 2)
                if r == 2:
                    line([(x - 5, y + 4), (x + 4, y + 9)], accent, 2)
        arc = ease((u - 0.55) / 0.45)
        if arc:
            d.arc(box(186, 60, 220, 175), 245, 245 + 360 * arc, fill=RED, width=7)
            x, y = (
                203 + 17 * cos((245 + 360 * arc) * pi / 180),
                117 + 57 * sin((245 + 360 * arc) * pi / 180),
            )
            line([(x, y), (x + 42, y - 52)], INK, 6)
            line([(x + 10, y - 12), (x + 42, y - 52)], GOLD, 3)
    elif kind == "steady":
        oval(180, 193, 78, 8, accent)
        poly(
            [
                (52, 93),
                (308, 93),
                (284, 150),
                (248, 181),
                (215, 194),
                (145, 194),
                (112, 181),
                (76, 150),
            ],
            "#8ac5c2",
        )
        for j in range(3):
            d.arc(
                box(64 + j * 9, 16 + j * 10, 296 - j * 9, 180 - j * 3),
                34,
                146,
                fill=accent,
                width=5,
            )
        oval(180, 93, 128, 46, RICE, INK)
        oval(180, 93, 118, 38, accent)
        for j in range(3):
            y = 76 + 17 * j
            line(
                [
                    (x, y + (1 - p) * 13 * sin(x / 17 - 9 * p + j))
                    for x in range(90, 272, 2)
                ],
                "#c9f7ec",
                3,
            )
        oval(180, 93, 121, 41, None, GOLD)
        for x in (125, 180, 235):
            oval(x, 155, 4, 4, RICE)
    elif kind == "pace":
        for j in range(4):
            line(
                [(x, 86 + j * 38 + 3 * sin(x / 20 + 4 * u)) for x in range(34, 327, 3)],
                accent,
                2,
            )

        def boat(x, y, k, color):
            def pt(a, b):
                return (x + a * k, y + b * k)

            poly(
                [
                    pt(-75, -10),
                    pt(-36, -4),
                    pt(45, -4),
                    pt(79, -17),
                    pt(51, 10),
                    pt(-47, 10),
                ],
                color,
            )
            d.pieslice(
                box(*pt(-46, -58), *pt(35, 33)),
                180,
                360,
                fill=color,
                outline=INK,
                width=4,
            )
            for a in (-29, -14, 1, 16):
                line([pt(a, -46 + abs(a + 6) * 0.38), pt(a + 6, -13)], GOLD, 2)
            line([pt(35, -13), pt(35, -41), pt(54, -41)], INK, 2)
            oval(*pt(51, -30), 6 * k, 9 * k, RED, GOLD)
            line([pt(-81, 15), pt(63, 15)], RICE, 3)

        boat(81 + 213 * p, 78, 0.59, "#687988")
        boat(82 + 160 * p, 114, 0.42, "#576978")
        boat(117 + 65 * u, 178, 1.13, accent)
    elif kind == "join":
        gap = 56 * (1 - p)
        for side, c in ((-1, accent), (1, GOLD)):
            a = 180 + side * gap
            b = a + side * 100
            poly(
                [
                    (b, 64),
                    (a, 64),
                    (a, 99),
                    (a + 38, 99),
                    (a + 38, 143),
                    (a, 143),
                    (a, 177),
                    (b, 177),
                ],
                c,
            )
            for j in range(3):
                line(
                    [(b - side * 12, 81 + j * 37), (b - side * 55, 78 + j * 37)],
                    RICE,
                    2,
                )
    elif kind == "save":
        for i in range(3):
            v = ease(u * 2 - i * 0.5)
            coin(180 + (i - 1) * 100 * (1 - v), 50 + 97 * v - 27 * sin(pi * v))
        poly(
            [
                (130, 101),
                (230, 101),
                (215, 121),
                (261, 169),
                (247, 209),
                (113, 209),
                (99, 169),
                (145, 121),
            ],
            accent,
        )
        line([(136, 120), (222, 120)], GOLD, 7)
        oval(180, 165, 30, 30, RED, GOLD)
        coin(180, 165)
    elif kind == "prune":
        line([(89, 207), (139, 142), (166, 90), (219, 35)], INK, 9)
        for x, y in [(198, 48), (158, 94), (127, 142)]:
            poly([(x, y), (x - 35, y - 11), (x - 48, y - 39), (x - 14, y - 28)], accent)
        for i in range(2):
            q = ease(u * 1.8 - i * 0.8)
            x, y = 137 + i * 35 + q * 42, 145 - i * 61 + q * 180
            line([(x, y), (x + 59, y - 5), (x + 115, y - 39)], INK, 5)
            oval(x + 92, y - 39, 17, 11, GOLD, INK)
            oval(x + 51, y + 7, 14, 9, accent)
            if 0 < q < 0.95:
                x, y = 137 + i * 35, 145 - i * 61
                for sign in (-1, 1):
                    line(
                        [(x - 8, y + sign * 23), (x + 18, y), (x + 44, y - sign * 23)],
                        RED,
                        4,
                    )
    else:
        raise ValueError(kind)
    # Feathered paper-coloured rim separates the ink from dark footage.
    rim = Image.new("RGBA", canvas.size, RICE)
    rim.putalpha(canvas.getchannel("A").filter(ImageFilter.GaussianBlur(9)))
    rim.alpha_composite(canvas)
    return rim.resize((360, 240), Image.Resampling.LANCZOS)


def draw(top, event, t, y, alpha, accent):
    from .monthly_art import brushline, center, topcall
    from .monthly_direction import TEXT_LEFT, TEXT_RIGHT, TITLE_TOP

    s = event["story"]
    u = max(0, min(1, (t * 1000 - s["atMs"]) / (s["finishMs"] - s["atMs"])))
    right = event["side"] == "right"
    w = round(346 * event["scale"])
    im = vignette(s["kind"], u, accent).resize(
        (w, round(w * 2 / 3)), Image.Resampling.LANCZOS
    )
    center(top, im, 843 if right else 237, y, alpha)
    x = TEXT_LEFT + 270 if right else TEXT_RIGHT - 270
    y = max(TITLE_TOP + 60, y)
    label = event["label"]
    size = min(105, 540 // len(label))
    topcall(top, label, x, y, size, alpha, True, accent)
    brushline(
        top,
        x - size * len(label) * 0.48,
        y + 65,
        size * len(label) * 0.96 * ease((t - event["startMs"] / 1000) / 0.45),
        alpha,
        accent,
    )
