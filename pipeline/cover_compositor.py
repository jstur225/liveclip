# -*- coding: utf-8 -*-
"""Legacy deterministic cover matting and composition tooling.

CP-01 can use this module for structural calibration. SH-01 intentionally uses
an outlined sticker treatment, so its production path keeps the cut-out subject's
original pixels and renders the background, contour, accents, and text locally.
This prevents API redraws from changing the face, body, clothing, or gesture.

Run with the project-local cover environment::

    .venv-cover/Scripts/python.exe -m pipeline.cover_compositor verify
    .venv-cover/Scripts/python.exe -m pipeline.cover_compositor matte ...
    .venv-cover/Scripts/python.exe -m pipeline.cover_compositor compose-sh01 ...
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[1]
MODEL_HOME = ROOT / "models" / "cover-matting"
MODEL_PATH = MODEL_HOME / "models" / "birefnet-portrait" / "birefnet-portrait.onnx"
MODEL_NAME = "birefnet-portrait"
MODEL_SIZE = 972_666_916
MODEL_SHA256 = "1ba1c8ff5a7bbfadc8d8d13fb11d7be793f91f23d9d466549e37a854f6668f99"
FONT_PATH = ROOT / "assets" / "fonts" / "NotoSansSC-VF.ttf"
DISPLAY_FONT_PATH = ROOT / "assets" / "fonts" / "ZCOOLKuaiLe-Regular.ttf"
SERIF_FONT_PATH = ROOT / "assets" / "fonts" / "NotoSerifCJKsc-Black.otf"
CANVAS_SIZE = (1080, 1440)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_runtime(full_hash: bool = False) -> dict:
    """Verify that all portable assets exist under the repository root."""
    problems: list[str] = []
    if not MODEL_PATH.is_file():
        problems.append(f"缺少本地抠图模型：{MODEL_PATH}")
    elif MODEL_PATH.stat().st_size != MODEL_SIZE:
        problems.append(
            f"模型大小异常：{MODEL_PATH.stat().st_size}，预期 {MODEL_SIZE}"
        )
    if not FONT_PATH.is_file():
        problems.append(f"缺少项目字体：{FONT_PATH}")
    if not DISPLAY_FONT_PATH.is_file():
        problems.append(f"缺少SH-01展示字体：{DISPLAY_FONT_PATH}")
    if not SERIF_FONT_PATH.is_file():
        problems.append(f"缺少BG-01宋体：{SERIF_FONT_PATH}")
    if full_hash and MODEL_PATH.is_file() and _sha256(MODEL_PATH) != MODEL_SHA256:
        problems.append("模型 SHA-256 校验失败，文件可能不完整")
    if problems:
        raise RuntimeError("\n".join(problems))
    return {
        "project_root": str(ROOT),
        "model": str(MODEL_PATH.relative_to(ROOT)),
        "model_size": MODEL_PATH.stat().st_size,
        "model_sha256": MODEL_SHA256,
        "font": str(FONT_PATH.relative_to(ROOT)),
        "display_font": str(DISPLAY_FONT_PATH.relative_to(ROOT)),
        "serif_font": str(SERIF_FONT_PATH.relative_to(ROOT)),
        "portable": True,
    }


def extract_subject(source_path: Path, subject_path: Path, mask_path: Path) -> dict:
    """Extract a full person once and derive the mask from the same inference."""
    verify_runtime()
    os.environ["REMBG_HOME"] = str(MODEL_HOME)

    # Import only after REMBG_HOME is fixed. This prevents user-cache downloads.
    from rembg import new_session, remove

    source = Image.open(source_path).convert("RGB")
    session = new_session(MODEL_NAME)
    subject = remove(source, session=session, decontaminate=True).convert("RGBA")
    alpha = subject.getchannel("A")
    if alpha.getbbox() is None:
        raise RuntimeError("抠图结果为空：没有识别到人物")

    subject_path.parent.mkdir(parents=True, exist_ok=True)
    mask_path.parent.mkdir(parents=True, exist_ok=True)
    subject.save(subject_path)
    alpha.save(mask_path)
    return {
        "source": str(source_path),
        "subject": str(subject_path),
        "mask": str(mask_path),
        "model": MODEL_NAME,
        "model_path": str(MODEL_PATH.relative_to(ROOT)),
        "source_size": list(source.size),
        "subject_bbox": list(alpha.getbbox()),
    }


def _cover_image(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    src = image.convert("RGB")
    scale = max(size[0] / src.width, size[1] / src.height)
    resized = src.resize(
        (round(src.width * scale), round(src.height * scale)), Image.Resampling.LANCZOS
    )
    left = (resized.width - size[0]) // 2
    top = (resized.height - size[1]) // 2
    return resized.crop((left, top, left + size[0], top + size[1]))


def _paper_background(size: tuple[int, int], seed: int = 42) -> Image.Image:
    """Warm deterministic placeholder; production may supply an API background."""
    width, height = size
    image = Image.new("RGB", size)
    pixels = image.load()
    rng = random.Random(seed)
    for y in range(height):
        t = y / max(1, height - 1)
        base = (247 - round(7 * t), 243 - round(6 * t), 235 - round(4 * t))
        for x in range(width):
            noise = rng.choice((-2, -1, 0, 0, 0, 1, 2))
            pixels[x, y] = tuple(max(0, min(255, c + noise)) for c in base)
    return image


def _font(size: int) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(str(FONT_PATH), size=size)
    try:
        font.set_variation_by_name("Black")
    except (AttributeError, OSError):
        pass
    return font


def _display_font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(DISPLAY_FONT_PATH), size=size)


def _serif_font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(SERIF_FONT_PATH), size=size)


def _fit_font(text: str, max_width: int, max_height: int, max_size: int) -> ImageFont.FreeTypeFont:
    probe = Image.new("L", (4, 4))
    draw = ImageDraw.Draw(probe)
    low, high = 12, max_size
    best = _font(low)
    while low <= high:
        middle = (low + high) // 2
        candidate = _font(middle)
        box = draw.textbbox((0, 0), text, font=candidate, stroke_width=0)
        width, height = box[2] - box[0], box[3] - box[1]
        if width <= max_width and height <= max_height:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


def _draw_fitted_text(
    layer: Image.Image,
    text: str,
    area: tuple[int, int, int, int],
    fill: str,
    max_size: int,
    align: str = "center",
) -> dict:
    x0, y0, x1, y1 = area
    font = _fit_font(text, x1 - x0, y1 - y0, max_size)
    draw = ImageDraw.Draw(layer)
    box = draw.textbbox((0, 0), text, font=font)
    width, height = box[2] - box[0], box[3] - box[1]
    if align == "left":
        x = x0 - box[0]
    elif align == "right":
        x = x1 - width - box[0]
    else:
        x = x0 + ((x1 - x0) - width) // 2 - box[0]
    y = y0 + ((y1 - y0) - height) // 2 - box[1]
    draw.text((x, y), text, font=font, fill=fill)
    actual = draw.textbbox((x, y), text, font=font)
    if actual[0] < 0 or actual[1] < 0 or actual[2] > layer.width or actual[3] > layer.height:
        raise RuntimeError(f"文字溢出画布：{text} -> {actual}")
    return {"text": text, "bbox": list(actual), "font_size": font.size, "fill": fill}


def _fit_font_with_stroke(
    text: str,
    max_width: int,
    max_height: int,
    max_size: int,
    stroke_width: int,
    display_font: bool = False,
    serif_font: bool = False,
) -> ImageFont.FreeTypeFont:
    probe = Image.new("L", (4, 4))
    draw = ImageDraw.Draw(probe)
    low, high = 12, max_size
    loader = _serif_font if serif_font else (_display_font if display_font else _font)
    best = loader(low)
    while low <= high:
        middle = (low + high) // 2
        candidate = loader(middle)
        box = draw.textbbox(
            (0, 0), text, font=candidate, stroke_width=stroke_width
        )
        width, height = box[2] - box[0], box[3] - box[1]
        if width <= max_width and height <= max_height:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


def _vertical_gradient(size: tuple[int, int], top: str, bottom: str) -> Image.Image:
    width, height = size
    top_rgb = tuple(int(top[i:i + 2], 16) for i in (1, 3, 5))
    bottom_rgb = tuple(int(bottom[i:i + 2], 16) for i in (1, 3, 5))
    gradient = Image.new("RGBA", size)
    draw = ImageDraw.Draw(gradient)
    for y in range(height):
        t = y / max(1, height - 1)
        color = tuple(round(a + (b - a) * t) for a, b in zip(top_rgb, bottom_rgb))
        draw.line((0, y, width, y), fill=(*color, 255))
    return gradient


def _draw_gradient_fitted_text(
    layer: Image.Image,
    text: str,
    area: tuple[int, int, int, int],
    top_color: str,
    bottom_color: str,
    max_size: int,
    stroke_width: int = 10,
    stroke_fill: str = "#FFFFFF",
    shadow_fill: str = "#35215E",
    rounded_display: bool = False,
    display_font: bool = False,
    serif_font: bool = False,
) -> dict:
    """Fit one line independently, then render gradient fill and clean outline."""
    x0, y0, x1, y1 = area
    font = _fit_font_with_stroke(
        text, x1 - x0, y1 - y0, max_size, stroke_width, display_font, serif_font
    )
    probe = ImageDraw.Draw(Image.new("L", (4, 4)))
    raw = probe.textbbox((0, 0), text, font=font, stroke_width=stroke_width)
    text_width, text_height = raw[2] - raw[0], raw[3] - raw[1]
    x = x0 + ((x1 - x0) - text_width) // 2 - raw[0]
    y = y0 + ((y1 - y0) - text_height) // 2 - raw[1]

    draw = ImageDraw.Draw(layer)
    draw.text(
        (x + 3, y + 5), text, font=font, fill=shadow_fill,
        stroke_width=stroke_width + 3, stroke_fill=shadow_fill,
    )
    draw.text(
        (x, y), text, font=font, fill=stroke_fill,
        stroke_width=stroke_width, stroke_fill=stroke_fill,
    )
    actual = draw.textbbox(
        (x, y), text, font=font, stroke_width=stroke_width
    )
    fill_mask = Image.new("L", layer.size, 0)
    ImageDraw.Draw(fill_mask).text((x, y), text, font=font, fill=255)
    if rounded_display:
        fill_mask = fill_mask.filter(ImageFilter.MaxFilter(5))
        fill_mask = fill_mask.filter(ImageFilter.GaussianBlur(1.4))
        fill_mask = fill_mask.point(lambda value: 255 if value >= 72 else 0)

    # Span the complete gradient inside this glyph block. A canvas-wide
    # gradient makes a title in the top fifth look almost flat-colored.
    gradient_height = max(1, actual[3] - actual[1])
    block_gradient = _vertical_gradient(
        (layer.width, gradient_height), top_color, bottom_color
    )
    gradient = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    gradient.alpha_composite(block_gradient, (0, actual[1]))
    layer.alpha_composite(
        Image.composite(gradient, Image.new("RGBA", layer.size), fill_mask)
    )

    if actual[0] < 0 or actual[1] < 0 or actual[2] > layer.width or actual[3] > layer.height:
        raise RuntimeError(f"文字溢出画布：{text} -> {actual}")
    return {
        "text": text,
        "bbox": list(actual),
        "font_size": font.size,
        "width_ratio": (actual[2] - actual[0]) / layer.width,
        "fill": [top_color, bottom_color],
        "stroke_width": stroke_width,
        "stroke_fill": stroke_fill,
        "gradient_scope": "glyph_bbox",
        "rounded_display": rounded_display,
        "font_role": (
            "bg01_serif" if serif_font else
            ("sh01_display" if display_font else "body")
        ),
    }


def _cool_gray_background(size: tuple[int, int]) -> Image.Image:
    """Deterministic low-saturation SH-01 surface with subtle depth."""
    width, height = size
    image = Image.new("RGB", size)
    draw = ImageDraw.Draw(image)
    for y in range(height):
        t = y / max(1, height - 1)
        color = (
            round(224 - 17 * t),
            round(231 - 18 * t),
            round(235 - 15 * t),
        )
        draw.line((0, y, width, y), fill=color)
    return image


def _draw_sh01_accents(layer: Image.Image) -> list[dict]:
    """Draw small icon-only green/yellow doodles; never render text or numbers."""
    draw = ImageDraw.Draw(layer)
    green = "#2F7D45"
    pale = "#FFF6B8"
    white = "#FFFFFF"
    records: list[dict] = []

    # Left sparkle.
    star = [(88, 430), (108, 475), (158, 486), (117, 516), (128, 566),
            (88, 538), (47, 566), (60, 516), (18, 486), (68, 475)]
    draw.polygon(star, fill=pale, outline=white)
    draw.line(star + [star[0]], fill=green, width=9, joint="curve")
    records.append({"kind": "sparkle", "bbox": [18, 430, 158, 566]})

    # Upper-right energy arcs.
    for offset in (0, 30, 60):
        draw.arc((890 + offset, 330 - offset, 1070 + offset, 490 - offset),
                 205, 285, fill=white, width=18)
        draw.arc((890 + offset, 330 - offset, 1070 + offset, 490 - offset),
                 205, 285, fill=green, width=8)
    records.append({"kind": "energy_arcs", "bbox": [890, 270, 1080, 490]})

    # Lower-right accents live above the subtitle zone; bottom placement gets
    # hidden by a four-character subtitle that intentionally fills the width.
    draw.arc((870, 705, 1025, 875), 35, 325, fill=white, width=18)
    draw.arc((870, 705, 1025, 875), 35, 325, fill=green, width=8)
    draw.line((1000, 735, 1032, 708), fill=white, width=16)
    draw.line((1000, 735, 1032, 708), fill=green, width=7)
    records.append({"kind": "lower_curl", "bbox": [870, 705, 1040, 880]})

    stem = [(900, 855), (932, 900), (966, 955)]
    draw.line(stem, fill=white, width=18)
    draw.line(stem, fill=green, width=8)
    for cx, cy, angle in ((900, 865, -1), (950, 890, 1), (976, 940, 1)):
        box = (cx - 42, cy - 26, cx + 42, cy + 26)
        draw.ellipse(box, fill=pale, outline=white, width=12)
        draw.ellipse(box, outline=green, width=7)
        draw.line((cx - 25, cy, cx + 25, cy), fill=green, width=5)
    records.append({"kind": "leaves", "bbox": [850, 830, 1030, 970]})
    return records


def _sh01_scene_background(source_path: Path, crop_top: int) -> Image.Image:
    """Keep the real room and presentation screen, but lower competition."""
    source = Image.open(source_path).convert("RGB")
    width, height = CANVAS_SIZE
    if source.width == width and source.height >= crop_top + height:
        scene = source.crop((0, crop_top, width, crop_top + height))
    else:
        scene = _cover_image(source, CANVAS_SIZE)
    scene = ImageEnhance.Color(scene).enhance(0.62)
    scene = ImageEnhance.Contrast(scene).enhance(0.82)
    scene = ImageEnhance.Brightness(scene).enhance(1.03)
    scene = scene.filter(ImageFilter.GaussianBlur(0.7)).convert("RGBA")
    scene.alpha_composite(Image.new("RGBA", CANVAS_SIZE, (207, 218, 232, 42)))
    return scene.convert("RGB")


def _trim_subject(subject: Image.Image, padding: int = 4) -> Image.Image:
    alpha = subject.getchannel("A")
    bbox = alpha.getbbox()
    if bbox is None:
        raise RuntimeError("人物 PNG 的透明通道为空")
    x0, y0, x1, y1 = bbox
    return subject.crop(
        (
            max(0, x0 - padding),
            max(0, y0 - padding),
            min(subject.width, x1 + padding),
            min(subject.height, y1 + padding),
        )
    )


def compose_cp01(
    subject_path: Path,
    output_path: Path,
    background_path: Path | None = None,
    rear_lines: tuple[str, str] = ("知识", "付费"),
    connector: str = "的",
    front_lines: tuple[str, str] = ("黄金时代", "过去了么？"),
    subject_height: int = 960,
    subject_x: int = 285,
) -> dict:
    """Compose CP-01 as background -> rear type -> person -> front type."""
    verify_runtime()
    width, height = CANVAS_SIZE
    if background_path:
        background = _cover_image(Image.open(background_path), CANVAS_SIZE)
    else:
        background = _paper_background(CANVAS_SIZE)
    canvas = background.convert("RGBA")

    pink = "#E61B61"
    rear = Image.new("RGBA", CANVAS_SIZE, (0, 0, 0, 0))
    records: list[dict] = []
    rear_text = "".join(rear_lines)
    if len(rear_text) == 4:
        rear_areas = (
            (4, 4, 532, 390),
            (548, 4, 1076, 390),
            (4, 380, 532, 790),
            (548, 380, 1076, 790),
        )
        for index, (char, area) in enumerate(zip(rear_text, rear_areas), 1):
            records.append(
                _draw_fitted_text(
                    rear, char, area, pink, 430, "center"
                )
            )
    else:
        records.append(
            _draw_fitted_text(
                rear, rear_lines[0], (12, 4, 1068, 390), pink, 380, "center"
            )
        )
        records.append(
            _draw_fitted_text(
                rear, rear_lines[1], (12, 380, 1068, 790), pink, 380, "center"
            )
        )
    canvas.alpha_composite(rear)

    subject = _trim_subject(Image.open(subject_path).convert("RGBA"))
    scale = subject_height / subject.height
    subject = subject.resize(
        (round(subject.width * scale), round(subject.height * scale)), Image.Resampling.LANCZOS
    )
    subject_y = height - subject.height
    if subject_x < 0 or subject_x + subject.width > width:
        raise RuntimeError(
            f"人物越界：x={subject_x}, width={subject.width}, canvas={width}"
        )
    canvas.alpha_composite(subject, (subject_x, subject_y))

    front = Image.new("RGBA", CANVAS_SIZE, (0, 0, 0, 0))
    records.append(
        _draw_fitted_text(front, connector, (630, 800, 790, 940), pink, 130, "center")
    )
    records.append(
        _draw_fitted_text(front, front_lines[0], (18, 950, 1062, 1175), pink, 235, "center")
    )
    records.append(
        _draw_fitted_text(front, front_lines[1], (18, 1170, 1062, 1428), pink, 235, "center")
    )
    canvas.alpha_composite(front)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, quality=95)
    report = {
        "output": str(output_path),
        "canvas": list(CANVAS_SIZE),
        "layers": ["background", "rear_title", "original_subject", "front_title"],
        "subject_source": str(subject_path),
        "background_source": str(background_path) if background_path else "deterministic-paper",
        "subject_bbox": [subject_x, subject_y, subject_x + subject.width, subject_y + subject.height],
        "text": records,
        "font": str(FONT_PATH.relative_to(ROOT)),
        "person_repainted": False,
    }
    report_path = output_path.with_suffix(".json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def compose_sh01(
    subject_path: Path,
    output_path: Path,
    hero_label: str,
    subtitle_lines: tuple[str, ...],
    subject_height: int = 1140,
    subject_x: int = 150,
    text_width_ratio: float = 0.92,
    background_path: Path | None = None,
    background_crop_top: int = 480,
    align_to_background: bool = False,
) -> dict:
    """Compose SH-01 without repainting the identity or sharing subtitle font sizes."""
    verify_runtime()
    if len(hero_label.strip()) != 4:
        raise ValueError("SH-01 顶部主题必须正好4字")
    if len(subtitle_lines) not in (1, 2) or any(not line.strip() for line in subtitle_lines):
        raise ValueError("SH-01 完整标题必须拆成1~2个非空行")
    if not (0.86 <= text_width_ratio <= 0.94):
        raise ValueError("SH-01 文字目标宽度只允许画布的86%~94%")

    width, height = CANVAS_SIZE
    if background_path:
        canvas = _sh01_scene_background(
            background_path, background_crop_top
        ).convert("RGBA")
    else:
        canvas = _cool_gray_background(CANVAS_SIZE).convert("RGBA")

    accents = Image.new("RGBA", CANVAS_SIZE, (0, 0, 0, 0))
    accent_records = _draw_sh01_accents(accents)
    canvas.alpha_composite(accents)

    full_subject = Image.open(subject_path).convert("RGBA")
    source_bbox = full_subject.getchannel("A").getbbox()
    if source_bbox is None:
        raise RuntimeError("人物 PNG 的透明通道为空")
    padding = 4
    subject = _trim_subject(full_subject, padding=padding)
    if align_to_background:
        if not background_path:
            raise ValueError("按源场景对齐时必须提供 --background")
        with Image.open(background_path) as background_source:
            background_size = background_source.size
        if full_subject.size != background_size:
            raise ValueError("按源场景对齐要求人物PNG与背景原帧尺寸一致")
        subject_x = max(0, source_bbox[0] - padding)
        subject_y = max(0, source_bbox[1] - padding) - background_crop_top
    else:
        scale = subject_height / subject.height
        subject = subject.resize(
            (round(subject.width * scale), round(subject.height * scale)),
            Image.Resampling.LANCZOS,
        )
        subject_y = height - subject.height
    if subject_x < 0 or subject_x + subject.width > width:
        raise RuntimeError(
            f"人物越界：x={subject_x}, width={subject.width}, canvas={width}"
        )

    # Intentional sticker contour: exactly 5px growth at final 1080px width.
    alpha = subject.getchannel("A")
    outline_alpha = alpha.filter(ImageFilter.MaxFilter(11))
    outline = Image.new("RGBA", subject.size, (145, 99, 242, 0))
    outline.putalpha(outline_alpha)
    canvas.alpha_composite(outline, (subject_x, subject_y))
    canvas.alpha_composite(subject, (subject_x, subject_y))

    text_layer = Image.new("RGBA", CANVAS_SIZE, (0, 0, 0, 0))
    margin = round(width * (1 - text_width_ratio) / 2)
    text_records: list[dict] = []
    text_records.append(_draw_gradient_fitted_text(
        text_layer,
        hero_label,
        (margin, 12, width - margin, 326),
        "#6741D9",
        "#9A70F2",
        max_size=340,
        stroke_width=11,
        rounded_display=True,
        display_font=True,
    ))

    if len(subtitle_lines) == 1:
        areas = ((margin, 1080, width - margin, 1405),)
    else:
        areas = (
            (margin, 965, width - margin, 1168),
            (margin, 1168, width - margin, 1418),
        )
    subtitle_colors = (("#101010", "#101010"), ("#6741D9", "#9A70F2"))
    for index, (line, area) in enumerate(zip(subtitle_lines, areas)):
        top_color, bottom_color = subtitle_colors[index]
        text_records.append(_draw_gradient_fitted_text(
            text_layer,
            line,
            area,
            top_color,
            bottom_color,
            max_size=320,
            stroke_width=9,
            shadow_fill="#242028",
        ))
    canvas.alpha_composite(text_layer)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, quality=95)
    report = {
        "template": "SH-01",
        "output": str(output_path),
        "canvas": list(CANVAS_SIZE),
        "layers": [
            "source_scene_background" if background_path else "deterministic_cool_background",
            "green_vector_accents",
            "purple_subject_contour",
            "original_pixel_subject",
            "independently_fitted_text",
        ],
        "subject_source": str(subject_path),
        "subject_source_sha256": _sha256(subject_path),
        "background_source": str(background_path) if background_path else None,
        "background_crop_top": background_crop_top if background_path else None,
        "subject_aligned_to_source_scene": align_to_background,
        "subject_bbox": [
            subject_x, subject_y, subject_x + subject.width, subject_y + subject.height,
        ],
        "subject_outline_px": 5,
        "person_repainted": False,
        "text_target_width_ratio": text_width_ratio,
        "text": text_records,
        "accents": accent_records,
        "font": str(FONT_PATH.relative_to(ROOT)),
        "display_font": str(DISPLAY_FONT_PATH.relative_to(ROOT)),
    }
    output_path.with_suffix(".json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def compose_bg01(
    background_path: Path,
    subject_path: Path,
    output_path: Path,
    hook_lines: tuple[str, ...],
    subject_height: int = 1218,
    subject_x: int = 88,
    subject_y: int = 222,
    hook_width_ratio: float = 0.90,
) -> dict:
    """Compose BG-01 as API rear plate -> original subject -> local hook."""
    verify_runtime()
    if len(hook_lines) not in (1, 2) or any(not line.strip() for line in hook_lines):
        raise ValueError("BG-01 钩子必须是1~2个非空行")
    if not (0.82 <= hook_width_ratio <= 0.92):
        raise ValueError("BG-01 钩子目标宽度只允许画布的82%~92%")
    if not background_path.is_file() or not subject_path.is_file():
        raise FileNotFoundError("BG-01 背景板或原像素人物不存在")

    width, height = CANVAS_SIZE
    canvas = _cover_image(Image.open(background_path), CANVAS_SIZE).convert("RGBA")

    subject = _trim_subject(Image.open(subject_path).convert("RGBA"))
    scale = subject_height / subject.height
    subject = subject.resize(
        (round(subject.width * scale), round(subject.height * scale)),
        Image.Resampling.LANCZOS,
    )
    if (
        subject_x < 0 or subject_y < 0 or
        subject_x + subject.width > width or subject_y + subject.height > height
    ):
        raise RuntimeError(
            f"人物越界：bbox={[subject_x, subject_y, subject_x + subject.width, subject_y + subject.height]}"
        )

    # A restrained warm 4px rim separates black clothing from the dark plate.
    alpha = subject.getchannel("A")
    rim_alpha = alpha.filter(ImageFilter.MaxFilter(9))
    rim = Image.new("RGBA", subject.size, (207, 141, 53, 0))
    rim.putalpha(rim_alpha)
    canvas.alpha_composite(rim, (subject_x, subject_y))
    canvas.alpha_composite(subject, (subject_x, subject_y))

    hook_layer = Image.new("RGBA", CANVAS_SIZE, (0, 0, 0, 0))
    margin = round(width * (1 - hook_width_ratio) / 2)
    if len(hook_lines) == 1:
        areas = ((margin, 1125, width - margin, 1425),)
    else:
        areas = (
            (margin, 945, width - margin, 1195),
            (margin, 1190, width - margin, 1435),
        )
    hook_records: list[dict] = []
    for line, area in zip(hook_lines, areas):
        hook_records.append(_draw_gradient_fitted_text(
            hook_layer,
            line,
            area,
            "#FADE8F",
            "#B87420",
            max_size=235,
            stroke_width=3,
            stroke_fill="#2B1606",
            shadow_fill="#050200",
            serif_font=True,
        ))
    canvas.alpha_composite(hook_layer)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, quality=95)
    report = {
        "template": "BG-01",
        "output": str(output_path),
        "canvas": list(CANVAS_SIZE),
        "layers": [
            "api_person_free_rear_plate",
            "warm_subject_rim",
            "original_pixel_subject",
            "local_foreground_hook",
        ],
        "background_source": str(background_path),
        "background_source_sha256": _sha256(background_path),
        "background_plate_requires_human_free_review": True,
        "subject_source": str(subject_path),
        "subject_source_sha256": _sha256(subject_path),
        "subject_bbox": [
            subject_x, subject_y, subject_x + subject.width, subject_y + subject.height,
        ],
        "subject_rim_px": 4,
        "person_repainted": False,
        "hook_target_width_ratio": hook_width_ratio,
        "hook": hook_records,
        "serif_font": str(SERIF_FONT_PATH.relative_to(ROOT)),
    }
    output_path.with_suffix(".json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本地人物抠图与确定性封面合成")
    sub = parser.add_subparsers(dest="command", required=True)

    verify = sub.add_parser("verify", help="核验项目内模型与字体")
    verify.add_argument("--full-hash", action="store_true", help="同时校验 973MB 模型哈希")

    matte = sub.add_parser("matte", help="从真实源帧提取原像素人物")
    matte.add_argument("--input", required=True, type=Path)
    matte.add_argument("--subject", required=True, type=Path)
    matte.add_argument("--mask", required=True, type=Path)

    compose = sub.add_parser("compose", help="用四层结构合成 CP-01 封面")
    compose.add_argument("--subject", required=True, type=Path)
    compose.add_argument("--output", required=True, type=Path)
    compose.add_argument(
        "--background",
        required=True,
        type=Path,
        help="已验收的无人无字真实场景背景；生产 CLI 禁止使用纯色占位底",
    )
    compose.add_argument("--rear-lines", nargs=2, default=["知识", "付费"])
    compose.add_argument("--connector", default="的")
    compose.add_argument("--front-lines", nargs=2, default=["黄金时代", "过去了么？"])
    compose.add_argument("--subject-height", type=int, default=960)
    compose.add_argument("--subject-x", type=int, default=285)

    sh01 = sub.add_parser("compose-sh01", help="用原像素人物确定性合成 SH-01 封面")
    sh01.add_argument("--subject", required=True, type=Path)
    sh01.add_argument("--output", required=True, type=Path)
    sh01.add_argument("--hero-label", required=True, help="额外四字顶部主题")
    sh01.add_argument("--subtitle-lines", nargs="+", required=True,
                      help="完整飞书标题的1~2行拆分")
    sh01.add_argument("--subject-height", type=int, default=1140)
    sh01.add_argument("--subject-x", type=int, default=150)
    sh01.add_argument("--text-width-ratio", type=float, default=0.92)
    sh01.add_argument("--background", type=Path,
                      help="保留的真实源场景；会做冷灰蓝弱化而不是清空")
    sh01.add_argument("--background-crop-top", type=int, default=480)
    sh01.add_argument("--align-to-background", action="store_true",
                      help="按源坐标把原像素人物叠回真实场景")

    bg01 = sub.add_parser("compose-bg01", help="用API无人后景+原像素人物合成BG-01")
    bg01.add_argument("--background", required=True, type=Path)
    bg01.add_argument("--subject", required=True, type=Path)
    bg01.add_argument("--output", required=True, type=Path)
    bg01.add_argument("--hook-lines", nargs="+", required=True)
    bg01.add_argument("--subject-height", type=int, default=1218)
    bg01.add_argument("--subject-x", type=int, default=88)
    bg01.add_argument("--subject-y", type=int, default=222)
    bg01.add_argument("--hook-width-ratio", type=float, default=0.90)
    return parser


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    print("[legacy-cover] 警告：此 CLI 仅用于历史模板校准，不属于正式状态机。",
          file=sys.stderr)
    args = _build_parser().parse_args()
    try:
        if args.command == "verify":
            result = verify_runtime(args.full_hash)
        elif args.command == "matte":
            result = extract_subject(args.input, args.subject, args.mask)
        elif args.command == "compose":
            result = compose_cp01(
                subject_path=args.subject,
                output_path=args.output,
                background_path=args.background,
                rear_lines=tuple(args.rear_lines),
                connector=args.connector,
                front_lines=tuple(args.front_lines),
                subject_height=args.subject_height,
                subject_x=args.subject_x,
            )
        elif args.command == "compose-sh01":
            result = compose_sh01(
                subject_path=args.subject,
                output_path=args.output,
                hero_label=args.hero_label,
                subtitle_lines=tuple(args.subtitle_lines),
                subject_height=args.subject_height,
                subject_x=args.subject_x,
                text_width_ratio=args.text_width_ratio,
                background_path=args.background,
                background_crop_top=args.background_crop_top,
                align_to_background=args.align_to_background,
            )
        else:
            result = compose_bg01(
                background_path=args.background,
                subject_path=args.subject,
                output_path=args.output,
                hook_lines=tuple(args.hook_lines),
                subject_height=args.subject_height,
                subject_x=args.subject_x,
                subject_y=args.subject_y,
                hook_width_ratio=args.hook_width_ratio,
            )
    except Exception as exc:
        print(f"[cover-compositor] ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
