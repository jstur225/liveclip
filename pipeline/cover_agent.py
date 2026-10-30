# -*- coding: utf-8 -*-
"""Legacy BG-01/SH-01/CP-01 research task preparation and audit.

The agent separates semantic layout planning from paid image generation. Every
layout must concatenate exactly to the approved Feishu title before a request is
allowed. Generated covers still require human visual review for identity and
rendered text.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from PIL import Image

from .publish_text_policy import (
    load_publish_lexicon,
    normalize_cover_item,
    rewrite_generated_text,
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def strip_management_prefix(title: str) -> str:
    return re.sub(r"^(?:D\d+|第[一二三四五六七八九十百零〇两\d]+条)\s*[｜|]\s*", "", title).strip()


SUPPORTED_TEMPLATES = ("BG-01", "SH-01", "CP-01")


def _infer_template(item: dict) -> str:
    if "topicGlyphs" in item or "hookLines" in item:
        return "BG-01"
    if "heroLabel" in item or "subtitleLines" in item or "mainHook" in item:
        return "SH-01"
    return "CP-01"


def assembled_text(item: dict, template: str | None = None) -> str:
    template = template or _infer_template(item)
    if template == "BG-01":
        return "".join([
            item.get("topicGlyphs", ""),
            *item.get("hookLines", []),
            item.get("supportingLine", ""),
        ])
    if template == "SH-01":
        return "".join(item.get("subtitleLines", []))
    if template == "CP-01":
        return "".join([
            item.get("leading", ""),
            item.get("rear", ""),
            item.get("connector", ""),
            *item.get("frontLines", []),
        ])
    raise ValueError(f"未知封面模板：{template}")


def _visible_length(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def validate_item(item: dict, template: str | None = None) -> None:
    template = template or _infer_template(item)
    if template not in SUPPORTED_TEMPLATES:
        raise ValueError(f"未知封面模板：{template}")
    exact = strip_management_prefix(item["title"])
    assembled = assembled_text(item, template)
    if assembled != exact:
        raise ValueError(
            f"D{item.get('index')} {template} 文字分层无法还原标题：{assembled!r} != {exact!r}"
        )
    if template == "BG-01":
        topic = re.sub(r"\s+", "", item.get("topicGlyphs", ""))
        hooks = item.get("hookLines", [])
        support = item.get("supportingLine", "")
        if len(topic) != 4 or re.search(r"[^\u3400-\u9fffA-Za-z0-9]", topic):
            raise ValueError(f"D{item.get('index')} BG-01 四宫格主题必须正好4个文字或数字")
        if len(hooks) not in (1, 2) or any(not line for line in hooks):
            raise ValueError(f"D{item.get('index')} BG-01 底部主钩子只允许1~2行")
        if any(_visible_length(line) > 10 for line in hooks):
            raise ValueError(f"D{item.get('index')} BG-01 主钩子单行不得超过10字")
        if support and _visible_length(support) > 14:
            raise ValueError(f"D{item.get('index')} BG-01 辅助行不得超过14字")
    elif template == "SH-01":
        hero = re.sub(r"\s+", "", item.get("heroLabel", ""))
        subtitles = item.get("subtitleLines", [])
        if len(hero) != 4 or re.search(r"[^\u3400-\u9fffA-Za-z0-9]", hero):
            raise ValueError(f"D{item.get('index')} SH-01 顶部主题必须正好4个文字或数字")
        if len(subtitles) not in (1, 2) or any(not line for line in subtitles):
            raise ValueError(f"D{item.get('index')} SH-01 完整飞书标题只允许拆成1~2行")
        if any(_visible_length(line) > 12 for line in subtitles):
            raise ValueError(f"D{item.get('index')} SH-01 标题单行不得超过12字")
    else:
        if not item.get("rear") or not item.get("frontLines"):
            raise ValueError(f"D{item.get('index')} CP-01 缺少后层主题或前层标题")
        if len(item["frontLines"]) not in (1, 2):
            raise ValueError(f"D{item.get('index')} CP-01 前层标题只允许1~2行")


def _template_prompt(item: dict, template: str) -> str:
    if template == "BG-01":
        hook = " / ".join(item["hookLines"])
        supporting = item.get("supportingLine") or "无"
        glyphs = list(item["topicGlyphs"])
        return f"""TEMPLATE — BG-01 BLACK-GOLD FOUR-QUADRANT
- four monumental topic glyphs in a strict 2x2 field behind the subject: {item['topicGlyphs']}
- exact quadrant placement and reading order: upper-left {glyphs[0]}, upper-right {glyphs[1]}, lower-left {glyphs[2]}, lower-right {glyphs[3]}
- one dominant dimensional gold hook in the lower fifth: {hook}
- one optional flatter cream-gold contextual line, visibly secondary: {supporting}

The 2x2 topic field is the defining structure. Each glyph owns one large quadrant around and behind the head and shoulders, using sharp Song/Ming-inspired display forms, warm metallic-gold faces, restrained bright upper-left bevels, and deep bronze-black extrusion down-right. The subject may occlude a limited center portion, but all four glyphs must remain recognizable at thumbnail size. Never collapse them into one ordinary line, two small horizontal title rows, or foreground stickers.

Transform the source room into one coherent near-black premium knowledge/private-library environment with restrained warm shelf lighting, dark wood or black panels, and at most one globe or orbital motif. The original blue presentation screen must not remain bright blue or compete with the gold hierarchy. Use one strongest glow behind/above the head, a subtle warm rim light on dark clothing, and active dark negative space around the face and pointing hand.

Place the hook in the lower fifth as exactly the supplied one or two lines. Fit each hook line independently to about 82-92% of canvas width, allowing different font sizes so both lines have comparable visual width. Use dimensional cream-gold or metallic-gold display lettering with a controlled black shadow; do not add a supporting line when its approved value is 无.

Input image 1 contains reference-only contamination: its original woman, the central translucent play triangle, and all phrases such as 星盘沙龙, 黑金私享馆, and 人均30w+的VIP都在玩什么 must not be copied, imitated, or replaced with similar promotional copy. Do not create playful stickers, rounded cards, random seals, English filler, fake logos, watermarks, or multiple competing glows."""
    if template == "SH-01":
        subtitles = " / ".join(item["subtitleLines"])
        return f"""TEMPLATE — SH-01 PURPLE SOCIAL-KNOWLEDGE STICKER
- exactly four enormous hero-label glyphs across the very top: {item['heroLabel']}
- the complete Feishu title below the subject as one or two subtitle lines: {subtitles}

The four-glyph hero label is the primary visual anchor. It must occupy about 88-94% of canvas width in the top 22% of the cover, using a deep-to-light purple gradient (#6741D9 to #9A70F2), extremely heavy rounded display strokes, a clean thick white outline equivalent to about 12px at 1080px width, and a restrained dark separation shadow. Never move this hero label into the middle or lower half.

Keep the real subject as the second visual layer, large and recognizable, starting below and slightly overlapping the top title zone without covering the four glyphs. Trace the entire visible person with one consistent purple contour equivalent to about 5px at final 1080px width (about 10px in a 2160px request). This contour is intentional; no accidental white halo, double edge, or cutout seam.

Place the complete Feishu title in the lower half as one or two readable subtitle lines. Use black for the first line and purple for the second when two lines are supplied, both with crisp white outlines and compact heavy lettering. The subtitles may overlap the torso but not the face or key hand gesture.

Fit each supplied subtitle line independently to about 86-94% of the canvas width. Do not force both lines to share one font size: a short four-character second line must become much larger and fill the same visual width as a longer first line.

Retain the real TV/presentation screen, wall, and recognizable live-room spatial context from input image 2. Apply a low-saturation cool gray-blue treatment and reduce background contrast, but never erase the scene into a clean solid-color backdrop. Add 2-4 small hand-drawn green accent graphics with optional pale-yellow fill in visible negative-space zones. Every accent must remain visibly present in the final image instead of being buried under the subject or width-filling subtitles. Keep them away from the face, hand, and text. They must contain no letters, numbers, pseudo-text, speech copy, or series number. The faint creator/platform mark near the lower-right corner of input image 1 is reference contamination: do not reproduce, imitate, transform, or replace it with any mark; keep that area clean. Keep the result energetic, credible, and uncluttered."""
    leading = item.get("leading") or "无"
    connector = item.get("connector") or "无"
    front = " / ".join(item["frontLines"])
    return f"""TEMPLATE — CP-01 DISTRESSED PINK DEPTH TYPE
- small leading text: {leading}
- enormous rear-layer topic: {item['rear']}
- small connector: {connector}
- enormous foreground lines: {front}

Match the visual master's extremely bold, wide, blocky Chinese display lettering, not an ordinary sans-serif. Use one consistent saturated pink-red #E61B61. The rear topic fills the upper half and sits behind the woman. Foreground lines fill the lower half and may cover the body, but never the face or pointing hand. Use only refined tiny paper/ink grain. No transparent holes, large holes, rectangular cutouts, dashed gaps, or broken strokes."""


def build_prompt(item: dict, template: str | None = None) -> str:
    template = template or _infer_template(item)
    validate_item(item, template)
    exact = strip_management_prefix(item["title"])
    template_rules = _template_prompt(item, template)
    if template == "SH-01":
        approved_copy = f"""APPROVED COPY BLOCKS — render both exactly once and add no other cover copy:
1. four-glyph top hero label: {item['heroLabel']}
2. complete Feishu title in the supplied subtitle line breaks: {' / '.join(item['subtitleLines'])}

The hero label is an approved four-character semantic summary and may repeat concepts from the full title. The full title itself must remain character-for-character exact:
{exact}"""
    else:
        approved_copy = f"""APPROVED COPY — render only this exact title, character for character:
{exact}"""
    return f"""Use case: identity-preserve
Asset type: native 3:4 premium Chinese short-video cover, final delivery about 1080x1440
Input image 1: the {template} visual master for style, typography, scale, palette, texture, and depth only.
Input image 2: the sole identity source for the real subject, including face, age, body, clothing, jewelry, and the exact visible expression and gesture.

Create one unified, naturally rendered cover. The subject and designed environment must share coherent light direction, color temperature, grain, edge treatment, and spatial atmosphere. Never make the person look accidentally pasted onto the background; intentional SH-01 sticker edges still need clean, consistent outlines. For SH-01, match input image 1's approved rounded playful hero-label skeleton and its obvious full-height deep-purple-to-light-purple gradient; do not substitute a generic square sans-serif headline.

IDENTITY LOCK
Match input image 2 exactly. Do not beautify into another person. Do not warp the face, fingers, arm, clothing, jewelry, or body proportions. This is a single generation from the original identity source; do not infer identity from text in the visual master.

{approved_copy}

SEMANTIC LAYERS — their reading-order concatenation is already validated against the exact title.
{template_rules}

TEXT ACCURACY AND BOUNDS
Keep every approved glyph and punctuation mark fully inside the 3:4 canvas. Render each specified copy block exactly once, without omissions, misspellings, duplicated characters inside a block, or altered line order. The management prefix such as D2｜is metadata and must never appear.

BACKGROUND
Follow the selected template's background rule and fill the entire canvas. If the result faithfully retains part of the source scene, its presentation screen, slide content, venue labels, numbers, or existing words may remain; they are environmental evidence rather than additional cover copy.

FORBIDDEN
No border, frame, card crop, invented secondary headline, invented promotional copy, added logo, watermark, missing title character, duplicated title character, misspelling, collage look, face drift, or warped hand. Do not treat faithful source-scene screen text as invented cover copy.
"""


def build_bg01_plate_prompt(item: dict) -> str:
    """Build the one-image API prompt for a person-free BG-01 rear plate."""
    validate_item(item, "BG-01")
    glyphs = list(item["topicGlyphs"])
    return f"""Use case: style-transfer
Asset type: native 3:4 BG-01 rear background plate, 2160x2880
Input image 1: black-gold style reference only. It controls the premium dark-library environment, metallic-gold depth, shelf lighting, globe/orbital motif, and rear-glyph scale.

PRIMARY REQUEST
Generate a completely person-free black-gold knowledge/private-library background plate. This is not a finished cover. A real original-pixel speaker and foreground hook will be added locally afterward.

APPROVED REAR COPY — render these four glyphs exactly once and no other words:
{item['topicGlyphs']}

Place them as four monumental rear-layer metallic-gold glyphs in this exact 2x2 reading field:
- upper-left: {glyphs[0]}
- upper-right: {glyphs[1]}
- lower-left: {glyphs[2]}
- lower-right: {glyphs[3]}

Each glyph must remain recognizable at thumbnail size while leaving a natural central overlap zone for the later speaker. Use sharp Song/Ming-inspired display forms, bright upper-left gold bevels, darker bronze lower-right faces, and restrained deep extrusion. Keep the bottom 28% as a dark, text-free foreground-hook zone. Preserve enough dark negative space through the center for a woman whose torso starts left-of-center and whose arm extends horizontally toward the right.

HARD NO-HUMAN CONSTRAINT
No person, face, head, skin, hair, body, arm, hand, finger, clothing, jewelry, portrait, human silhouette, mannequin, or human-shaped shadow. Remove the reference woman completely. Do not create a replacement person.

REFERENCE CONTAMINATION — REMOVE COMPLETELY
Do not copy the translucent play triangle or any reference phrases including 星盘沙龙, 黑金私享馆, or 人均30w+的VIP都在玩什么. No hook lines yet. No supporting copy, English filler, logo, watermark, seal, border, card, sticker, or pseudo-text.

SCENE
Use one coherent near-black luxury knowledge room with restrained warm shelf lighting, dark wood or black panels, and at most one globe or orbital motif. Keep one strongest warm glow near the upper center and avoid clutter. Fill the complete 3:4 canvas without a frame."""


def prepare(plan_path: Path, out_dir: Path) -> dict:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    publish_lexicon = load_publish_lexicon()
    template = plan.get("template", "CP-01")
    if template not in SUPPORTED_TEMPLATES:
        raise ValueError(f"未知封面模板：{template}")
    mode = plan.get("mode", "production")
    master_status = plan.get("visualMasterStatus", "approved")
    if mode not in ("calibration", "production"):
        raise ValueError("mode 只允许 calibration 或 production")
    if master_status not in ("reference", "approved"):
        raise ValueError("visualMasterStatus 只允许 reference 或 approved")
    if mode == "production" and master_status != "approved":
        raise ValueError("正式生产必须使用人工批准的视觉母版")
    visual_master = Path(plan["visualMaster"])
    identity_source = Path(plan["identitySource"])
    if not visual_master.is_file() or not identity_source.is_file():
        raise FileNotFoundError("视觉母版或身份原帧不存在")
    out_dir.mkdir(parents=True, exist_ok=True)
    renderer = {
        "SH-01": "local-original-pixel-compositor",
        "BG-01": "api-rear-plate-plus-local-subject-hook",
        "CP-01": "api-integrated-redraw",
    }[template]
    tasks = []
    publish_changes = []
    for raw_item in plan["items"]:
        item, item_changes = normalize_cover_item(raw_item, publish_lexicon)
        publish_changes.extend(item_changes)
        validate_item(item, template)
        prompt_path = out_dir / f"d{item['index']:02d}-prompt.txt"
        prompt_text = (
            build_bg01_plate_prompt(item)
            if template == "BG-01" else build_prompt(item, template)
        )
        prompt_text, prompt_changes = rewrite_generated_text(
            prompt_text, publish_lexicon, field="封面提示词",
            context={"index": int(item["index"])})
        publish_changes.extend(prompt_changes)
        prompt_path.write_text(prompt_text, encoding="utf-8")
        output_name = (
            f"d{item['index']:02d}-local-result.png"
            if template in ("SH-01", "BG-01") else f"d{item['index']:02d}-api-result.png"
        )
        task = {
            "index": item["index"],
            "template": template,
            "renderer": renderer,
            "title": item["title"],
            "exactText": strip_management_prefix(item["title"]),
            "assembledText": assembled_text(item, template),
            "displayCopy": (
                {"heroLabel": item["heroLabel"], "subtitleLines": item["subtitleLines"]}
                if template == "SH-01" else {"title": strip_management_prefix(item["title"])}
            ),
            "prompt": str(prompt_path),
            "output": str(out_dir / output_name),
            "status": "prepared",
        }
        if template == "SH-01":
            task["localComposition"] = {
                "command": "pipeline.cover_compositor compose-sh01",
                "requiresOriginalPixelSubject": True,
                "personRepaintAllowed": False,
                "subjectOutlinePx": 5,
                "subtitleWidthRatioRange": [0.86, 0.94],
                "subtitleLinesFitIndependently": True,
            }
        elif template == "BG-01":
            task["backgroundPlate"] = {
                "command": "pipeline.cover --background-plate",
                "output": str(out_dir / f"d{item['index']:02d}-api-background.png"),
                "personAllowed": False,
                "approvedRearGlyphs": item["topicGlyphs"],
                "bottomHookZoneMustRemainEmpty": True,
            }
            task["localComposition"] = {
                "command": "pipeline.cover_compositor compose-bg01",
                "requiresOriginalPixelSubject": True,
                "personRepaintAllowed": False,
                "hookLines": item["hookLines"],
                "hookWidthRatioRange": [0.82, 0.92],
                "hookLinesFitIndependently": True,
            }
        tasks.append(task)
    report = {
        "schemaVersion": 2,
        "template": template,
        "mode": mode,
        "visualMasterStatus": master_status,
        "productionEligible": mode == "production" and master_status == "approved",
        "visualMaster": str(visual_master),
        "visualMasterSha256": _sha256(visual_master),
        "identitySource": str(identity_source),
        "identitySourceSha256": _sha256(identity_source),
        "requestPolicy": {
            "preparedLocallyOnly": True,
            "renderer": renderer,
            "apiRequestAllowed": template != "SH-01",
            "oneRequestPerItem": template != "SH-01",
            "retryOnlyAfterHardFailure": True,
            "neverUseGeneratedIdentitySource": True,
            "observedCostUsdPerImage": 0.019,
        },
        "publishLexiconFingerprint": publish_lexicon.fingerprint,
        "publishTextChanges": publish_changes,
        "tasks": tasks,
    }
    (out_dir / "cover-tasks.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def qa(task_path: Path) -> dict:
    report = json.loads(task_path.read_text(encoding="utf-8"))
    for task in report["tasks"]:
        output = Path(task["output"])
        if not output.is_file() or output.stat().st_size == 0:
            task["technicalQa"] = {"pass": False, "reason": "missing output"}
            continue
        with Image.open(output) as image:
            width, height = image.size
        ratio_ok = width * 4 == height * 3
        template = task.get("template", report.get("template", "CP-01"))
        local_audit_ok = True
        local_audit = None
        if template == "SH-01":
            audit_path = output.with_suffix(".json")
            if not audit_path.is_file():
                local_audit_ok = False
                local_audit = {"pass": False, "reason": "missing local composition audit"}
            else:
                audit = json.loads(audit_path.read_text(encoding="utf-8"))
                subtitle_records = audit.get("text", [])[1:]
                subtitle_widths_ok = bool(subtitle_records) and all(
                    0.86 <= float(entry.get("width_ratio", 0)) <= 0.94
                    for entry in subtitle_records
                )
                checks = {
                    "personNotRepainted": audit.get("person_repainted") is False,
                    "originalPixelLayer": "original_pixel_subject" in audit.get("layers", []),
                    "sourceSceneBackground": "source_scene_background" in audit.get("layers", []),
                    "subjectAlignedToScene": audit.get("subject_aligned_to_source_scene") is True,
                    "outlineIs5px": audit.get("subject_outline_px") == 5,
                    "subtitleLinesIndependentlyFillWidth": subtitle_widths_ok,
                    "heroUsesDisplayFont": bool(audit.get("text")) and
                        audit["text"][0].get("font_role") == "sh01_display",
                    "heroGradientUsesGlyphBounds": bool(audit.get("text")) and
                        audit["text"][0].get("gradient_scope") == "glyph_bbox",
                    "greenAccentsPresent": len(audit.get("accents", [])) >= 2,
                }
                local_audit_ok = all(checks.values())
                local_audit = {"pass": local_audit_ok, "checks": checks}
        elif template == "BG-01":
            audit_path = output.with_suffix(".json")
            if not audit_path.is_file():
                local_audit_ok = False
                local_audit = {"pass": False, "reason": "missing local composition audit"}
            else:
                audit = json.loads(audit_path.read_text(encoding="utf-8"))
                hook_records = audit.get("hook", [])
                hook_widths_ok = bool(hook_records) and all(
                    0.82 <= float(entry.get("width_ratio", 0)) <= 0.92
                    for entry in hook_records
                )
                checks = {
                    "personNotRepainted": audit.get("person_repainted") is False,
                    "personFreeApiRearPlate": (
                        "api_person_free_rear_plate" in audit.get("layers", [])
                    ),
                    "originalPixelLayer": "original_pixel_subject" in audit.get("layers", []),
                    "localForegroundHook": "local_foreground_hook" in audit.get("layers", []),
                    "subjectRimIs4px": audit.get("subject_rim_px") == 4,
                    "hookLinesIndependentlyFillWidth": hook_widths_ok,
                    "hookUsesSerifFont": bool(hook_records) and all(
                        entry.get("font_role") == "bg01_serif" for entry in hook_records
                    ),
                    "backgroundPlateMarkedForHumanFreeReview": (
                        audit.get("background_plate_requires_human_free_review") is True
                    ),
                }
                local_audit_ok = all(checks.values())
                local_audit = {"pass": local_audit_ok, "checks": checks}
        template_review = {
            "BG-01": ["2x2 topic glyph readability", "metallic gold hierarchy", "single lower hook"],
            "SH-01": [
                "four-glyph purple gradient hero label in top 22%",
                "complete Feishu subtitle below subject",
                "consistent 5px-equivalent purple subject contour",
                "2-4 green icon-only accent graphics",
            ],
            "CP-01": ["front/back title depth", "fine-grain texture", "no transparent title holes"],
        }[template]
        task["technicalQa"] = {
            "pass": ratio_ok and local_audit_ok,
            "size": [width, height],
            "ratio": width / height,
            "exact3x4": ratio_ok,
            "sha256": _sha256(output),
            "localCompositionAudit": local_audit,
            "requiresHumanReview": [
                "exact rendered text", "face identity", "hands", "font character",
                "fine-grain texture", "no border or clipping",
                "distinguish faithful scene text from invented cover copy",
                *(["API rear plate contains no person, silhouette, or mannequin"]
                  if template == "BG-01" else []),
                *template_review,
            ],
        }
    qa_path = task_path.with_name("cover-qa.json")
    qa_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print("[legacy-cover] 警告：此 CLI 不属于正式状态机；新批次请使用 pipeline.xingzuo_cover。",
          file=sys.stderr)
    parser = argparse.ArgumentParser(description="遗留 BG-01/SH-01/CP-01 研究与技术审计")
    sub = parser.add_subparsers(dest="command", required=True)
    p_prepare = sub.add_parser("prepare")
    p_prepare.add_argument("--plan", required=True, type=Path)
    p_prepare.add_argument("--out-dir", required=True, type=Path)
    p_qa = sub.add_parser("qa")
    p_qa.add_argument("--tasks", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = prepare(args.plan, args.out_dir) if args.command == "prepare" else qa(args.tasks)
    except Exception as exc:
        print(f"[cover-agent] ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
