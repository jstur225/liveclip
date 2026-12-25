"""Art direction for new covers. No style presets or generation references."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from . import config
from .core.utils import read_json
from .isolated_agent import fingerprint

VERSION = 1
BRIEF = """本轮逐条独立做封面设计。先读当前老师和账号的视觉档案，保持已分配的版式、文案和人物边界。
在 reason 中说明本期内容、服装、场景、光线怎样影响设计，和同批作品相比有哪些新处理。没有对照时只说明本期构思。
在 prompt 的自由描述中写出能直接画出来的决定。主标题交代字形特点、字距或边距、与背景的明度关系及本题独有的细节。
副标题交代阅读顺序与主标题的呼应。有卡片时设计主次、形态、材质、边缘、光影与叠放关系，说明图标如何传达各条含义。
无卡片版式用字、空间或光线建立层次，不添加卡片。装饰要能解释它与内容的关系。允许通过留白和比例完成简约设计。
同一品牌可有共同特征。避免套用上次的标题处理、卡片和装饰组合，禁止将单次样图作为固定母版。各项设计可合并描述，不照抄检查表。"""

PLAN = """检查本次提示词本身是否足以指导设计。只在理由里写创意、只给字体色号和位置、仅列默认卡片加通用图标，
或只说精致高级却没有具体可见的设计决定，均应指出缺口并退回。按实际版式判断，不能强求装饰、图标或特效。
没有卡片时核对标题与空间的关系。退回时给出最小修改方向，不指定全批统一的材质或特效。"""

VISUAL = """再按实图给出四项判断。①设计完成度：指出标题字形与副标题层级的具体处理，有卡片时核对形态、主次和图标。
②精致度：看大图边缘、字形、光影和手机缩略图的阅读顺序。③协调性：检查人物、场景与图文是否共同表达本题。
④差异性：比较本批和近期作品，指出是否机械复用了同一套字效、卡片与装饰。品牌色、规定字体和指定版式相同不能单独作为退回依据。
精简但经过设计的画面可以通过。明显的默认模板感、细节粗糙、喧宾夺主、机械套版需将 passed 设为 false，给出具体证据和最小改法。
近期图片只用于查重，不作为风格参照；无对照时如实说明。reason 中总结关键判断。
返回的 JSON 另含 designEvidence 对象，含 finish、detail、coherence、variation 四个非空字符串，依次记录以上四项实图证据。"""


def enabled():
    return os.environ.get("LIVECLIP_COVER_DESIGN_REVIEW", "1").strip().lower() in {"1", "yes", "true", "on"}


def history(directory: Path, account: str, record_id: str) -> list[dict]:
    """Freeze up to three prior same-account masters for review, never for generation."""
    if not account or not isinstance(account, str):
        return []
    results = []
    seen = {record_id}
    reports = list(config.JOBS_DIR.glob("*/cover-production-complete.json"))
    reports.extend(config.JOBS_DIR.glob("*/cover-revisions/*/replacement.json"))
    for path in sorted(reports, key=lambda p: p.stat().st_mtime_ns, reverse=True):
        revised = path.name == "replacement.json"
        folder = (path.parents[2] if revised else path.parent).resolve()
        if folder == directory.resolve() or folder.parent != config.JOBS_DIR.resolve():
            continue
        try:
            report = read_json(folder / "cover-production-complete.json")
            task = read_json(folder / "cover-production-task.json")
            if report.get("productionFingerprint") != fingerprint(task):
                continue
            if revised:
                audit = read_json(path)
                if audit.get("phase") != "verified" or audit.get("originalBatch") != folder.name:
                    continue
            candidates = {i["recordId"]: i for i in task["items"] if i.get("account") == account}
            for row in report["items"]:
                key = row["recordId"]
                if key in seen or key not in candidates:
                    continue
                if revised and key != audit["recordId"]:
                    continue
                image = (path.parent / "master.png" if revised else folder / row["masterPath"]).resolve()
                digest = audit["masterSha256"] if revised else row["masterSha256"]
                if (not image.is_relative_to(folder) or not image.is_file()
                        or row["masterPath"] != candidates[key]["masterPath"]
                        or hashlib.sha256(image.read_bytes()).hexdigest() != digest):
                    continue
                results.append({"path": image.relative_to(config.JOBS_DIR.resolve()).as_posix(),
                                "sha256": digest, "layout": row["layout"]})
                seen.add(key)
                if len(results) == 3:
                    return results
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return results


def context(directory: Path, item: dict) -> dict:
    if not enabled():
        return {}
    return {"designReviewVersion": VERSION,
            "recentCovers": history(directory, item.get("account"), item["recordId"])}


def validate_evidence(result: dict) -> None:
    evidence = result.get("designEvidence")
    if not isinstance(evidence, dict) or any(
            not isinstance(evidence.get(key), str) or not evidence[key].strip()
            for key in ("finish", "detail", "coherence", "variation")):
        raise ValueError("独立审核缺少设计完成度、精致度、协调性或差异性的实图证据")
