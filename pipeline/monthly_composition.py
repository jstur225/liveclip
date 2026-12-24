"""Independent choices for the opening, spoken cues, annotations and reading order."""

from __future__ import annotations

from .workflow import WorkflowError

OPTIONS = {
    "navigation": ("overview", "index", "current", "transition", "none"),
    "emphasis": ("ink", "circle", "line", "halo"),
    "opening": ("free", "paper", "none"),
}
MODES = ("column", "phrase", "focus", "caption")


def check_composition(c):
    if (
        not isinstance(c, dict)
        or set(c) != set(OPTIONS) | {"series"}
        or not all(c[k] in choices for k, choices in OPTIONS.items())
        or not isinstance(c["series"], str)
        or not 0 < len(c["series"].strip()) <= 160
    ):
        raise WorkflowError(
            "需填写月度企划 series、片头 opening、导航 navigation 和强调方式 emphasis"
        )


def check_note(e):
    if e["mode"] not in MODES or e["motif"] != "ink":
        raise WorkflowError("自排讲解请选有效的 mode，配图单独作为图层编排")
    box = e["box"]
    if e["mode"] == "caption":
        if box != [] or e["label"] not in e["quote"]:
            raise WorkflowError("字幕批注只标原话，box 需为空数组")
        return
    if (
        not isinstance(box, list)
        or len(box) != 4
        or not all(type(v) is int for v in box)
    ):
        raise WorkflowError("讲解位置需填 [左,上,宽,高]")
    x, y, w, h = box
    if not (
        x >= 20 and y >= 68 and x + w <= 1060 and y + h <= 455 and w >= 120 and h >= 92
    ):
        raise WorkflowError("讲解框越界，请使用头顶安全区")
    if e["mode"] == "column" and (w < 223 or h < 220):
        raise WorkflowError("竖批需要足够的书写空间")
    if (
        e["mode"] == "phrase"
        and w < len(e["label"]) * 52
        or e["mode"] == "focus"
        and (w < 205 or h < 198)
    ):
        raise WorkflowError("留白不足以排下这句题字")


def period(title):
    raw = title[2:-1]
    if raw.isdigit():
        return int(raw)
    return (
        1
        if raw == "正"
        else [
            "一",
            "二",
            "三",
            "四",
            "五",
            "六",
            "七",
            "八",
            "九",
            "十",
            "十一",
            "十二",
        ].index(raw)
        + 1
    )


def structure(d):
    """Ignore asset names, palette, wording and tiny position changes."""
    direction = d["direction"]
    c = direction.get("composition", {})
    xs = [g[0] for g in direction["glyphs"]]
    opening = "无题"
    if xs:
        opening = (
            "通栏"
            if max(xs) - min(xs) > 565
            else (
                "左"
                if sum(xs) / len(xs) < 430
                else "右"
                if sum(xs) / len(xs) > 650
                else "中"
            )
        )
        if c.get("opening") == "paper":
            opening += "竖笺"
    cues = set()
    for e in d["events"]:
        mode = "情景" if "story" in e else e.get("mode", "横题")
        if "stage" in e:
            mode = "自由分镜"
            if "region" in e:
                mode += (
                    "前景"
                    if e["region"][1] >= 1350
                    else "上景"
                    if e["region"][3] <= 540
                    else "侧景"
                )
        if e.get("box"):
            x, _, w, _ = e["box"]
            mode += "左" if x + w / 2 < 425 else "右" if x + w / 2 > 655 else "中"
        cues.add(mode)
    bottom = any(
        l.get("zone") == "bottom"
        or l["kind"] in {"folio", "boat", "ducks", "water", "hills", "sprigs"}
        for l in direction["layers"]
    )
    from .monthly_stage import all_tracks

    bottom = bottom or any(
        any(f[2] >= 1500 for f in layer["frames"]) for layer in all_tracks(d)
    )
    if direction.get("camera"):
        cues.add("运镜")
    return {
        "opening": opening,
        "cues": sorted(cues),
        "navigation": c.get("navigation", "overview"),
        "emphasis": c.get("emphasis", "ink"),
        "foreground": bottom,
    }


def compare(summary, history):
    shape = summary["structure"]
    for old in history:
        if old.get("structure") is None or period(old["title"]) == period(
            summary["title"]
        ):
            continue
        same = [k for k, v in shape.items() if old["structure"].get(k) == v]
        if len(same) >= 4:
            return [
                f"与跨月作品《{old['title']}》的结构有 {len(same)}/5 项相同（{'、'.join(same)}）。请重排开场、讲解或导航，单换色和换图仍会重复。"
            ]
    return []
