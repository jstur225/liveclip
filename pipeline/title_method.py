"""Bundle the full default DBS title method for isolated, tool-free workers."""
from __future__ import annotations

import hashlib
import json
import argparse
from pathlib import Path

from .config import ROOT

DIRECTORY = ROOT / "references/dbs-title-method"
VERSION = "dbs-full-title-v1"
MAX_INPUT_BYTES = 128000
# Default method and its fallback scan. Cover design, new speech and optional
# multi-agent deep dives are not requested by this pipeline's title task.
METHOD_FILES = (
    "SKILL.md", "references/production-state.md", "references/material-selection.md",
    "references/topic-ladder.md", "references/angle-discovery-fast.md",
    "references/candidate-selection.md", "references/module-handoff.md",
    "references/writing-rules.md", "references/title-surfaces.md",
    "references/promise-check.md",
)

PLAN_SCHEMA = {
    "methodVersion": VERSION,
    "contentPromise": "整段正文提供什么，不只概括某一句",
    "audience": "具体人群及其处境",
    "anchors": [{"quote": "不可丢失的连续正文原话", "use": "在哪里保留或为何不采用"}],
    "angles": [{"topic": "真正不同的内容角度", "audience": "谁会关心",
                "whyCare": "为何在意及为何继续", "evidence": "正文连续原话",
                "titleExample": "这一角度的主标题示例"}],
    "selectedAngle": 0,
    "baselineComparison": "与输入原标题或原文强句比较，具体好在哪；无优势则保留原句",
}


def load_method(directory: Path | None = None) -> tuple[str, str]:
    directory = directory or DIRECTORY
    manifest = json.loads((directory / "upstream-manifest.json").read_text(encoding="utf-8"))
    sections, hashes = [], {}
    for name in METHOD_FILES:
        data = (directory / "upstream" / name).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if manifest["files"].get(name) != digest:
            raise ValueError(f"DBS标题方法源文件指纹不一致：{name}")
        hashes[name] = digest
        content = data.decode("utf-8-sig").replace("\r\n", "\n")
        sections.append(f"\n## DBS源文件：{name}\n\n{content}")
    fingerprint = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    return "\n".join(sections), fingerprint


def validate_plan(plan, clip_text: str) -> dict:
    """Check a generation trace, without judging or scoring its appeal."""
    if not isinstance(plan, dict) or plan.get("methodVersion") != VERSION:
        raise ValueError("缺少当前DBS标题方法的titlePlan")
    for key in ("contentPromise", "audience", "baselineComparison"):
        if not isinstance(plan.get(key), str) or not plan[key].strip():
            raise ValueError(f"titlePlan.{key}须填写具体内容")
    anchors, angles = plan.get("anchors"), plan.get("angles")
    if not isinstance(anchors, list) or not anchors:
        raise ValueError("titlePlan.anchors须保留原文素材")
    for anchor in anchors:
        if (not isinstance(anchor, dict) or not isinstance(anchor.get("quote"), str)
                or len(anchor["quote"]) < 2 or anchor["quote"] not in clip_text
                or not isinstance(anchor.get("use"), str) or not anchor["use"].strip()):
            raise ValueError("titlePlan.anchors须包含连续原话及采用说明")
    if not isinstance(angles, list) or not 1 <= len(angles) <= 4:
        raise ValueError("titlePlan.angles须比较1～4个可兑现方向，不凑数量")
    for angle in angles:
        if not isinstance(angle, dict) or any(not isinstance(angle.get(k), str) or not angle[k].strip()
                for k in ("topic", "audience", "whyCare", "evidence", "titleExample")):
            raise ValueError("每个DBS方向须说明选题、受众、观看理由、原话证据和标题示例")
        if len(angle["evidence"]) < 2 or angle["evidence"] not in clip_text:
            raise ValueError("DBS方向证据须为锁定正文连续原话")
    if type(plan.get("selectedAngle")) is not int or not 0 <= plan["selectedAngle"] < len(angles):
        raise ValueError("titlePlan.selectedAngle必须对应本次可用方向")
    return json.loads(json.dumps(plan, ensure_ascii=False))


def request_budget(material: dict, default: int) -> int:
    method = material.get("titleMethod") or {}
    return max(default, MAX_INPUT_BYTES) if method.get("version") == VERSION else default


def main():
    parser = argparse.ArgumentParser(description="Check or explicitly refresh the bundled DBS skill snapshot")
    parser.add_argument("--check-source", required=True, type=Path)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    source = args.check_source.resolve()
    files = [source / "SKILL.md", *sorted((source / "references").glob("*.md"))]
    if not files[0].is_file() or len(files) < len(METHOD_FILES):
        raise ValueError("DBS源Skill不完整")
    data = {p.relative_to(source).as_posix(): p.read_bytes() for p in files}
    hashes = {name: hashlib.sha256(value).hexdigest() for name, value in data.items()}
    saved = json.loads((DIRECTORY / "upstream-manifest.json").read_text(encoding="utf-8"))
    if args.refresh:
        from datetime import datetime
        from .core.utils import write_json
        for name, value in data.items():
            path = DIRECTORY / "upstream" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            # Preserve upstream bytes, including newline style, for provenance.
            path.write_bytes(value)
        write_json(DIRECTORY / "upstream-manifest.json", {
            "skill": "dbs-title-cover-intro", "source": str(source),
            "snapshotDate": datetime.now().strftime("%Y-%m-%d"), "files": hashes})
    else:
        if hashes != saved["files"] or any((DIRECTORY / "upstream" / name).read_bytes() != value
                                          for name, value in data.items()):
            raise SystemExit("DBS skill source and bundled snapshot differ; refresh explicitly after review")
    load_method()
    print(f"DBS title skill snapshot: {len(files)} files match")


if __name__ == "__main__":
    main()
