"""Shared layout validation and isolated reviews for formal and manual covers."""
from __future__ import annotations

import base64
import hashlib
from io import BytesIO
from pathlib import Path
import re

from PIL import Image, ImageDraw

from . import config, cover_design
from .core.utils import read_json
from .isolated_agent import fingerprint, run_task


class CoverLayoutError(ValueError):
    """A cover layout or review is incomplete or inconsistent."""


VERSION = 1
GEOMETRY_HEADING = "【版式固定骨架】"
LAYOUT_FIELDS = {
    "大字压顶": (3, 3, "top"),
    "巨字拆分": (0, 0, "split"),
    "科普问答": (3, 3, "top"),
    "清单风": (3, 5, "top"),
    "测评榜单": (3, 4, "top"),
    "种草推荐": (3, 3, "top"),
    "贴纸拼贴": (4, 6, "top"),
    "深底静谧": (0, 3, "top"),
    "田字压角": (0, 0, "left-corner"),
    "镜像对字": (0, 0, "right-corner"),
    "四角大字": (0, 0, "four-corners"),
}


def layout_spec(reference: Path, name: str) -> dict:
    canonical = "深底静谧" if name == "静谧聚焦" else name
    if canonical not in LAYOUT_FIELDS:
        raise CoverLayoutError(f"未知正式版式 {name!r}")
    heading = "静谧聚焦" if canonical == "深底静谧" else canonical
    text = reference.read_text(encoding="utf-8")
    pattern = rf"^## \d+\. {re.escape(heading)}\s*\n(.*?)(?=^## |\Z)"
    match = re.search(pattern, text, flags=re.MULTILINE | re.DOTALL)
    if not match:
        raise CoverLayoutError(f"版式参考缺少 {heading}")
    body = match[1].split("\n### ", 1)[0].strip()
    minimum, maximum, title_area = LAYOUT_FIELDS[canonical]
    return {"name": canonical, "cardCount": [minimum, maximum],
            "titleArea": title_area, "geometry": body}


def _four_han(text: str) -> bool:
    return bool(re.fullmatch(r"[\u3400-\u9fff]{4}", text))


def fixed_title_conflict(layout: str, main: str) -> str:
    if main and layout == "四角大字" and not _four_han(main):
        return "固定主标题不符合四角大字的四字要求"
    if main and layout == "巨字拆分" and not 4 <= len(main) <= 6:
        return "固定主标题不符合巨字拆分的 4–6 字要求"
    return ""


def compose_prompt(item: dict, draft: str) -> str:
    spec = item["layoutSpec"]
    label = f"D{item['index']} {spec['name']}"
    cards = item["informationCards"]
    minimum, maximum = spec["cardCount"]
    if not minimum <= len(cards) <= maximum:
        raise CoverLayoutError(f"{label} 需要 {minimum}–{maximum} 张信息卡，当前 {len(cards)} 张")
    main, subtitle = item["mainTitle"], item["subtitle"]
    if item.get("fixedMainTitle") and main != item["fixedMainTitle"]:
        raise CoverLayoutError(f"{label} 必须保留固定主标题原文")
    corner = item.get("cornerText", "")
    if draft.count(GEOMETRY_HEADING) > 1:
        raise CoverLayoutError(f"{label} 提示词含多个版式骨架")
    draft = draft.split(GEOMETRY_HEADING, 1)[0].strip()
    if len(draft) < 100 or not all(text and text in draft for text in (main, subtitle)):
        raise CoverLayoutError(f"{label} 提示词必须包含主副标题原文和完整创意要求")
    title_area = spec["titleArea"]
    text_fields = [f"主标题「{main}」", f"副标题「{subtitle}」"]
    if title_area in {"left-corner", "right-corner"}:
        if not _four_han(corner) or corner == main or corner not in draft:
            raise CoverLayoutError(f"{label} 需要与下方主标题不同的四字角部主题词，并写入提示词")
        text_fields.append(f"角部主题词「{corner}」")
    conflict = fixed_title_conflict(spec["name"], main)
    if conflict:
        raise CoverLayoutError(f"{label} {conflict}")
    card_texts = [f"「{card['text']}」" for card in cards]
    text_fields.append(f"{len(cards)} 张信息卡" + ("，依次为" + "、".join(card_texts) if cards else "，不画信息卡"))
    return (f"{draft}\n\n{GEOMETRY_HEADING}\n版式：{spec['name']}。"
            f"\n{spec['geometry']}\n\n本次填入文案：" + "；".join(text_fields)
            + "。底部 8% 保留无文字安全区。")


PLAN_INSTRUCTIONS = """独立审核封面生图提示词。输入含正式版式骨架和最终提示词。
核对标题位置、人物、卡片数量、必要视觉中心及前后遮挡。尤其查找自由描述与固定骨架互相冲突、
只贴版式名、擅自发明变体或下达另一套通用三卡构图。规则内可变项可以通过。
返回 {"passed": true/false, "reason": "具体判断，失败时指出冲突及改法"}。"""

VISUAL_INSTRUCTIONS = """你是独立的视觉审核 Agent。第一张图是本条实际待审封面，后续图片是本批
其他成图的对照缩略图，顺序见输入。请看图后逐项核对本条正式版式，以及实际使用的标题、人物、卡片、
视觉重心和前后穿插。不按提示词的自我描述判断。比较本条与同批其他正式版式，背景、左右翻转、
人物姿势和装饰变化本身不能证明版式变化；按参考规定的田字压角／镜像对字镜像关系允许并存。
如本条自身符合要求，而相似的另一张明显落错了版式，将问题归于另一张；如双方均缺少彼此应有的
构图区分，则本条也退回。返回 {"passed": true/false, "reason": "实图证据，失败时指出缺项或相似条目"}。
只有确实看到了本条图像才能作答。"""


def review_material(item: dict) -> dict:
    return {"index": item["index"], "layout": item["layoutSpec"],
            "mainTitle": item["mainTitle"], "subtitle": item["subtitle"],
            "cornerText": item.get("cornerText", ""),
            "informationCards": [card["text"] for card in item["informationCards"]]}


def _review(directory: Path, kind: str, item: dict, instructions: str,
            material: dict, subject: str, image_inputs: list[str] | None = None) -> dict:
    config.load_dotenv()
    request_material = {**material, "reviewSubject": subject}
    if image_inputs:
        request_material["reviewImages"] = image_inputs
    input_fp = fingerprint({"instructions": instructions, "material": request_material})
    task_id = f"cover-{kind}-d{item['index']}-{input_fp[:20]}"
    check_design = item.get("designReviewVersion") == cover_design.VERSION and kind == "visual"
    options = {"validate_result": cover_design.validate_evidence} if check_design else {}
    receipt = run_task(directory, task_id, instructions, request_material,
                       max_input_bytes=4_000_000 if image_inputs else 24_000, **options)
    result = receipt.get("result") or {}
    if (receipt.get("inputFingerprint") != input_fp
            or receipt.get("executionPolicy") != "fresh-hermes-no-tools-v1"
            or receipt.get("reviewSubject") != subject
            or not receipt.get("sessionId") or type(result.get("passed")) is not bool
            or not isinstance(result.get("reason"), str) or not result["reason"].strip()):
        raise CoverLayoutError(f"D{item['index']} {kind} 独立审核收据或结论无效")
    if check_design:
        cover_design.validate_evidence(result)
    return {"taskId": task_id, "sessionId": receipt["sessionId"], "inputFingerprint": input_fp,
            **({"designEvidence": result["designEvidence"]} if check_design else {}),
            "subject": subject, "passed": result["passed"], "reason": result["reason"].strip()}


def review_prompt(directory: Path, item: dict, prompt: str) -> dict:
    instructions = PLAN_INSTRUCTIONS
    if item.get("designReviewVersion") == cover_design.VERSION:
        instructions += "\n" + cover_design.PLAN
    return _review(directory, "plan", item, instructions,
                   {**review_material(item), "prompt": prompt}, hashlib.sha256(prompt.encode()).hexdigest())


def _image_data(image: Image.Image) -> str:
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=86)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def review_image(directory: Path, item: dict, path: Path, image_hash: str,
                 peers: list[tuple[dict, Path, str]], planning_review: dict) -> dict:
    with Image.open(path) as source:
        image = source.convert("RGB")
        image.thumbnail((1024, 1366))
        images = [_image_data(image)]
    for start in range(0, len(peers), 12):
        group = peers[start:start + 12]
        sheet = Image.new("RGB", (4 * 230, ((len(group) + 3) // 4) * 317), "#262626")
        draw = ImageDraw.Draw(sheet)
        for position, (peer, peer_path, _) in enumerate(group):
            x, y = position % 4 * 230, position // 4 * 317
            with Image.open(peer_path) as source:
                thumb = source.convert("RGB")
                thumb.thumbnail((224, 290))
                sheet.paste(thumb, (x, y + 22))
            draw.text((x + 2, y + 3), f"D{peer['index']}", fill="white")
        images.append(_image_data(sheet))
    instructions = VISUAL_INSTRUCTIONS
    extra = {}
    if item.get("designReviewVersion") == cover_design.VERSION:
        instructions += "\n" + cover_design.VISUAL
        instructions += "\n同批对照图之后依次是本图的手机缩略图、recentCovers 中的往期图。"
        image.thumbnail((225, 300))
        images.append(_image_data(image))
        recent = []
        root = config.JOBS_DIR.resolve()
        for ref in item.get("recentCovers", []):
            master = (root / ref["path"]).resolve()
            if not master.is_relative_to(root) or not master.is_file():
                continue
            content = master.read_bytes()
            if hashlib.sha256(content).hexdigest() != ref["sha256"]:
                continue
            with Image.open(BytesIO(content)) as past:
                past.thumbnail((225, 300))
                images.append(_image_data(past.convert("RGB")))
            recent.append({"layout": ref["layout"], "sha256": ref["sha256"]})
        extra = {"recentCovers": recent}
    receipt = _review(directory, "visual", item, instructions, {
        **extra,
        **review_material(item), "imageSha256": image_hash,
        "otherCovers": [{"index": peer["index"], "layout": peer["layoutSpec"]["name"],
                         "imageSha256": digest} for peer, _, digest in peers],
    }, image_hash, images)
    if receipt["sessionId"] == planning_review["sessionId"]:
        raise CoverLayoutError("成图审核复用了方案审核会话")
    return {**receipt, "imageSha256": image_hash}


def verify_receipt(directory: Path, review: dict, kind: str, index: int, subject: str) -> None:
    prefix = f"cover-{kind}-d{index}-"
    task_id = str(review.get("taskId") or "")
    input_fp = str(review.get("inputFingerprint") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", input_fp) or task_id != prefix + input_fp[:20]:
        raise CoverLayoutError(f"D{index} {kind} 审核编号无效")
    path = directory / "isolated-tasks" / f"{task_id}.json"
    if not path.is_file():
        raise CoverLayoutError(f"D{index} 缺少 {kind} 独立审核收据")
    receipt = read_json(path)
    result = receipt.get("result") or {}
    if (receipt.get("sessionId") != review.get("sessionId") or not review.get("sessionId")
            or receipt.get("executionPolicy") != "fresh-hermes-no-tools-v1"
            or receipt.get("inputFingerprint") != input_fp
            or receipt.get("reviewSubject") != subject or review.get("subject") != subject
            or type(result.get("passed")) is not bool or result["passed"] is not review.get("passed")
            or ("designEvidence" in review and result.get("designEvidence") != review["designEvidence"])
            or str(result.get("reason") or "").strip() != review.get("reason")):
        raise CoverLayoutError(f"D{index} {kind} 独立审核收据与运行记录不一致")
