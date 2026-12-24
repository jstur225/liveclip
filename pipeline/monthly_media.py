"""菲一月运。草稿和成片共用同一套原片时间轴、图层和画面坐标。"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import subprocess
import tempfile
from pathlib import Path

from . import monthly_sound, monthly_stage, monthly_story
from .config import FFMPEG_BIN, FFPROBE_BIN
from .monthly_composition import check_composition, check_note
from .monthly_direction import ELEMENTS, matches
from .workflow import WorkflowError

ASSETS = Path(__file__).resolve().parents[1] / "assets" / "feiyi-monthly"
MOTIFS = ("jade", "plum", "balance", "contract", "pair", "boat", "ink")
EFFECTS = {
    "sunlight",
    "twig",
    "folio",
    "wash",
    "bamboo",
    "petals",
    "blossom",
    "birds",
    "sun",
    "foil",
    "hills",
    "water",
    "boat",
    "ducks",
    "sprigs",
    "seal",
}
FPS = 30


def require(ok, message):
    if not ok:
        raise WorkflowError(message)


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def resources():
    files = [
        Path(__file__),
        Path(__file__).with_name("monthly_art.py"),
        Path(__file__).with_name("monthly_composition.py"),
        Path(__file__).with_name("monthly_lettering.py"),
        Path(__file__).with_name("monthly_direction.py"),
        *(
            Path(__file__).with_name(f"monthly_{n}.py")
            for n in ("story", "moves", "sound", "qa", "stage")
        ),
        *(
            ASSETS / name
            for name in ("配图.png", "青绿山水.png", "MaShanZheng-Regular.ttf")
        ),
        *(
            Path("C:/Windows/Fonts") / name
            for name in ("simfang.ttf", "simkai.ttf", "msyhbd.ttc", "georgiab.ttf")
        ),
    ]
    return {p.name: sha(p) for p in files}


def probe(path):
    result = subprocess.run(
        [
            FFPROBE_BIN,
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        check=False,
    )
    require(not result.returncode, "无法读取月运原片，请检查视频文件")
    info = json.loads(result.stdout)
    streams = info["streams"]
    v = next(
        (
            s
            for s in streams
            if s["codec_type"] == "video"
            and not s.get("disposition", {}).get("attached_pic")
        ),
        None,
    )
    require(
        v and any(s["codec_type"] == "audio" for s in streams), "月运原片须同时含音画"
    )
    w, h = v["width"], v["height"]
    rotation = next(
        (s["rotation"] for s in v.get("side_data_list", []) if "rotation" in s),
        v.get("tags", {}).get("rotate", 0),
    )
    if int(rotation) % 180:
        w, h = h, w
    duration = round(float(v.get("duration") or info["format"]["duration"]) * 1000)
    require(
        abs(w / h - 9 / 16) < 0.012 and duration > 1500,
        "菲一月运仅支持竖屏 9:16 完整口播",
    )
    return {"durationMs": duration, "width": w, "height": h}


def inspect_frames(path, duration, target):
    from PIL import Image

    sheet = Image.new("RGB", (972, 1152))
    colors = []
    for i in range(6):
        at = round((i + 0.5) * duration / 6)
        raw = subprocess.check_output(
            [
                FFMPEG_BIN,
                "-v",
                "error",
                "-ss",
                str(at / 1000),
                "-i",
                path,
                "-frames:v",
                "1",
                "-vf",
                "scale=324:576",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "-",
            ]
        )
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        sheet.paste(img, ((i % 3) * 324, (i // 3) * 576))

        def swatch(rect, frame=img):
            return "#" + frame.crop(rect).resize((1, 1)).tobytes().hex()

        colors.append(
            {
                "atMs": at,
                "background": swatch((25, 35, 290, 106)),
                "clothing": swatch((109, 451, 215, 514)),
            }
        )
    sheet.save(target, quality=92)
    return colors


def png_name(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[\w-]{1,72}\.png", value))


def check_direction(direction, duration):
    require(
        isinstance(direction, dict)
        and set(direction) - {"composition", "beats", "camera", "stage"}
        == {"concept", "titleFont", "captionFont", "entry", "layers", "glyphs"},
        "请为本期单独设计构图、字形、入场和动效图层",
    )
    require(
        isinstance(direction["concept"], str)
        and direction["concept"].strip()
        and direction["titleFont"] in ("brush", "kai", "fang")
        and direction["captionFont"] in ("brush", "kai", "fang")
        and direction["entry"] in ("rise", "unfold", "fade", "sweep")
        and isinstance(direction["layers"], list),
        "导演构思或字体、入场方式无效",
    )
    if "composition" in direction:
        check_composition(direction["composition"])
    if "camera" in direction:
        monthly_stage.check_camera(direction["camera"], duration)
    if "stage" in direction:
        monthly_stage.check_tracks(direction["stage"], 0, duration)
    for layer in direction["layers"]:
        keys = {"kind", "startMs", "endMs", "opacity"}
        kind = layer["kind"]
        a, b = layer["startMs"], layer["endMs"]
        require(
            type(a) is int
            and type(b) is int
            and 0 <= a < b <= duration
            and type(layer["opacity"]) in (float, int)
            and 0 < layer["opacity"] <= 1,
            "图层时间或透明度无效",
        )
        if kind == "curve" or png_name(kind):
            keys.update({"zone", "points", "width"})
            pts = layer["points"]
            curve = kind == "curve"
            require(
                layer["zone"] in ("top", "bottom")
                and isinstance(pts, list)
                and len(pts) == (4 if curve else 2)
                and all(
                    isinstance(p, list)
                    and len(p) == 2
                    and all(type(v) is int and -2160 <= v <= 2160 for v in p)
                    for p in pts
                )
                and type(layer["width"]) is int
                and 1 <= layer["width"] <= (90 if curve else 1620),
                "检查图层坐标、线宽或图片尺寸",
            )
            if curve:
                keys.add("color")
                require(
                    re.fullmatch("#[0-9a-fA-F]{6}", layer["color"]),
                    "曲线颜色应为十六进制色值",
                )
        else:
            require(kind in EFFECTS, "未知动效，请用本期透明 PNG 或自绘曲线")
        require(set(layer) == keys, "图层参数与动效类型不一致")


def check_design(plan, subs, duration, *, final=False):
    require(
        set(plan) - {"sound"}
        == {
            "title",
            "topY",
            "introMs",
            "accent",
            "atmosphere",
            "chapters",
            "events",
            "keywords",
            "rationale",
            "direction",
        },
        "视觉提案字段不完整或包含未知字段",
    )

    def number(n, a, b):
        return type(n) in (int, float) and a <= n <= b

    def ms(n, a, b):
        return type(n) is int and a <= n <= b

    def label(s, n):
        return (
            isinstance(s, str)
            and 0 < len(s) <= n
            and s == s.strip()
            and s.isprintable()
        )

    require(
        re.fullmatch(
            r"(甲木|乙木|丙火|丁火|戊土|己土|庚金|辛金|壬水|癸水)(正|十[一二]?|[一二三四五六七八九]|1[012]|[1-9])月",
            plan["title"],
        ),
        "题签需为日主和月份，例如辛金十二月",
    )
    require(
        ms(plan["introMs"], 1000, min(7000, duration))
        and ms(plan["topY"], 192, 310)
        and number(plan["atmosphere"], 0.2, 1)
        and label(plan["rationale"], 800),
        "检查片头时长、头顶留白、氛围强度与画面依据",
    )
    color = plan["accent"]
    element = plan["title"][1]
    require(
        isinstance(color, str)
        and re.fullmatch("#[0-9a-fA-F]{6}", color)
        and matches(element, color),
        f"{plan['title'][:2]}需用{element}的色系，例如{ELEMENTS[element][1]}。衣服和道具可用其他颜色。",
    )
    check_direction(plan["direction"], duration)
    beats = plan["direction"].get("beats")
    if beats is not None:
        monthly_story.check_beats(beats, subs)
    comp = plan["direction"].get("composition", {})
    glyphs = plan["direction"]["glyphs"]
    require(
        isinstance(glyphs, list)
        and len(glyphs) == (0 if comp.get("opening") == "none" else len(plan["title"])),
        "请逐字设计本期题签构图",
    )
    for glyph in glyphs:
        require(
            isinstance(glyph, list)
            and len(glyph) == 4
            and all(type(n) is int for n in glyph),
            "题签每字需要横纵坐标、大小和延迟",
        )
        x, y, size, delay = glyph
        require(
            62 <= size <= 252
            and size / 2 <= x <= 1080 - size / 2
            and 68 + size / 2 <= y <= 455 - size / 2
            and 0 <= delay <= plan["introMs"] - 500,
            "题签越界或入场过晚，请调整",
        )
    chapters = plan["chapters"]
    require(1 <= len(chapters) <= 5, "总览最多五章")
    last = -1
    for ch in chapters:
        require(
            set(ch) == {"startMs", "label"}
            and ms(ch["startMs"], last + 1, duration - 1)
            and label(ch["label"], 3),
            "章节必须依次递增且标签为一至三字",
        )
        last = ch["startMs"]
    require(chapters[0]["startMs"] == 0, "第一章从零开始")
    if "sound" in plan:
        monthly_sound.check(plan["sound"], chapters)
    last = plan["introMs"]
    require(
        plan["events"] or duration <= 7000 or (comp and plan["keywords"]),
        "完整月运需有随口播出现的画面提示",
    )
    if comp.get("opening") == "none":
        last = 0
    for e in plan["events"]:
        custom = "mode" in e or "box" in e
        require(
            (not custom or (comp and {"mode", "box"} <= set(e)))
            and set(e) - {"mode", "box", "story", "stage", "region"}
            == {"startMs", "endMs", "label", "motif", "side", "scale", "quote"}
            and ms(e["startMs"], last, duration - 600)
            and ms(e["endMs"], e["startMs"] + 600, duration)
            and (e["motif"] in MOTIFS or png_name(e["motif"]))
            and e["side"] in ("left", "right")
            and number(e["scale"], 0.55, 1.2)
            and label(e["label"], 8)
            and label(e["quote"], 36),
            "配图时间范围、内容、尺寸或叠放位置无效",
        )
        if custom:
            check_note(e)
        if "stage" in e:
            require(not custom and e["motif"] == "ink", "自由分镜不可叠加固定题图")
            monthly_stage.check_tracks(e["stage"], e["startMs"], e["endMs"], e["label"])
            if "story" in e:
                monthly_stage.check_region(e)
        require(
            "region" not in e or ("stage" in e and "story" in e),
            "仅自由情景需要验收区域",
        )
        if "story" in e:
            monthly_story.check_story(e, beats, subs)
        speech = "".join(
            s["text"]
            for s in subs
            if s["sourceStartMs"] < e["endMs"] and s["sourceEndMs"] > e["startMs"]
        )
        require(
            e["quote"] in speech,
            f"{e['startMs'] / 1000:g} 秒的配图依据已变化，请修订草稿",
        )
        last = e["endMs"]
    require(isinstance(plan["keywords"], dict), "关键词按字幕编号填写")
    for i, word in plan["keywords"].items():
        require(
            i.isdigit()
            and str(int(i)) == i
            and int(i) < len(subs)
            and label(word, 6)
            and (final or word in subs[int(i)]["text"]),
            "关键词须来自对应字幕",
        )


def captions(subs, keywords):
    """按标点优先拆长行。仅分配显示时间，原始音视频永不裁切。"""
    lines = []
    for i, item in enumerate(subs):
        start, end = item["sourceStartMs"], item["sourceEndMs"]
        if i + 1 < len(subs):
            end = min(end, subs[i + 1]["sourceStartMs"])
        require(end > start, "字幕时间重叠，需先核对原片时间轴")
        text = item["text"]
        key = keywords.get(str(i), "")
        if key not in text:
            key = ""
        seconds_per_char = (end - start) / (1000 * len(text))
        pos = 0
        while pos < len(text):
            stop = min(len(text), pos + 12)
            if stop < len(text):
                stop = next(
                    (
                        n
                        for n in range(stop, pos + 5, -1)
                        if text[n - 1] in "，。？！、； "
                    ),
                    stop,
                )
                pivot = text.rfind(key) if key else -1
                if pos < pivot < stop < pivot + len(key):
                    stop = pivot

            segment = text[pos:stop]
            lines.append(
                (
                    start / 1000 + pos * seconds_per_char,
                    start / 1000 + stop * seconds_per_char,
                    segment,
                    key if key in segment else "",
                )
            )
            pos = stop
    return lines


def render(source, output, design, subs, duration, *, draft):
    with tempfile.TemporaryDirectory(prefix="monthly-") as work:
        return _render(source, output, design, subs, duration, draft, Path(work))


def _render(source, output, design, subs, duration, draft, work):
    from . import monthly_qa
    from .monthly_art import scene

    lines = captions(subs, design["keywords"])
    chapters = tuple((c["startMs"] / 1000, c["label"]) for c in design["chapters"])
    plan = {**design, "durationMs": duration}
    plan.setdefault("_layout", {"side": "right", "idY": [1196]})
    sound = plan.get("sound", {})
    mixed = bool(
        sound.get("tracks")
        or (sound.get("foley") and any("story" in e for e in plan["events"]))
    )
    track = work / "mix.f32"
    audio = monthly_sound.mix(source, plan, track) if mixed else {"mode": "voice"}
    w, h = (720, 1280) if draft else (1080, 1920)
    # Overlay once on the same full-resolution canvas. Downsample only the review copy.
    camera = monthly_stage.camera_filter(design["direction"].get("camera"), FPS)
    staged = any(monthly_stage.all_tracks(design))
    split = 1080 if staged else 960
    graph = (
        f"[0:v]fps={FPS},scale=1080:1920,setsar=1{camera}[cam];"
        "[1:v]scale=out_color_matrix=bt709:out_range=tv,format=yuva420p,split[tt][bb];"
        f"[tt]crop=1080:{split}:0:0[title];[bb]crop=1080:840:0:{split}[low];"
        "[cam][title]overlay=0:0:shortest=1[tmp];"
        f"[tmp][low]overlay=0:1080:shortest=1,scale={w}:{h}[out]"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(".encoding.mp4")
    script = work / "layers.ffgraph"
    script.write_text(graph, encoding="ascii")
    cmd = [
        FFMPEG_BIN,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        source,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgba",
        "-s",
        f"1080x{split + 840}",
        "-r",
        str(FPS),
        "-i",
        "pipe:0",
        *([*monthly_sound.RAW, "-i", track] if mixed else []),
        "-filter_complex_script",
        script,
        "-map",
        "[out]",
        "-map",
        "2:a:0" if mixed else "0:a:0",
        "-pix_fmt",
        "yuv420p",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "22" if draft else "17",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        tmp,
    ]
    count = math.ceil(duration * FPS / 1000)
    points = monthly_qa.samples(plan, lines, count)
    refs = {}
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, bufsize=4194304) as process:
        try:
            for i in range(count):
                layers = scene(i / FPS, plan, chapters, lines)
                if i in points:
                    refs[i] = monthly_qa.reference(*layers)
                for layer in layers:
                    process.stdin.write(layer.tobytes())
            process.stdin.close()
        except BaseException:
            process.kill()
            raise
        require(process.wait() == 0, "月运编码失败，未发布")
    info = probe(tmp)
    require(
        (info["width"], info["height"]) == (w, h)
        and abs(info["durationMs"] - duration) <= 85,
        "成片尺寸或时长偏差过大，未发布",
    )
    info["mix"] = audio
    info["qa"] = monthly_qa.verify(tmp, plan, refs, output, mixed)
    tmp.replace(output)
    return info
