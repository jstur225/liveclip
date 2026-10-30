#!/usr/bin/env python
"""Read-only release audit for Git coverage of LiveClip's critical files."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CRITICAL_ROOTS = (
    ".claude",
    "assets",
    "config",
    "docs",
    "pipeline",
    "references",
    "scripts",
    "tests",
)
CRITICAL_FILES = (
    ".env.example",
    ".gitignore",
    "CLAUDE.md",
    "HERMES.md",
    "PROJECT_LOG.md",
    "README.md",
    "SKILL.md",
    "liveclip.ps1",
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-cover.txt",
)
CATALOGS = (
    "素材/陈安逸老师素材/写真素材/封面素材库/catalog.json",
    "素材/红莲老师素材/catalog.json",
    "素材/菲一老师素材/catalog.json",
)
REQUIRED_IGNORED_FILES = (
    "素材/菲一老师素材/贴片素材/5473496474347e2a466ab9d8ab54e56a.png",
)


def git(*args: str) -> str:
    completed = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args], cwd=ROOT, check=True,
        capture_output=True)
    return completed.stdout.decode("utf-8", errors="surrogateescape")


def relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def critical_paths(visible_paths: set[str]) -> set[str]:
    """Return release inputs, respecting .gitignore except for explicit assets."""
    paths = {
        path for path in visible_paths
        if path in CRITICAL_FILES
        or any(path == root or path.startswith(f"{root}/")
               for root in CRITICAL_ROOTS)
    }
    for name in CATALOGS:
        catalog_path = ROOT / name
        if not catalog_path.is_file():
            paths.add(name)
            continue
        paths.add(relative(catalog_path))
        try:
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for asset in catalog.get("assets", []):
            value = str(asset.get("masterPath") or "").strip()
            if value:
                paths.add(relative((catalog_path.parent / value).resolve()))
    paths.update(REQUIRED_IGNORED_FILES)
    return paths


def audit() -> dict:
    tracked = {line for line in git("ls-files").splitlines() if line}
    visible = tracked | {
        line for line in git("ls-files", "--others", "--exclude-standard").splitlines()
        if line
    }
    status = git("status", "--porcelain=v1", "--untracked-files=all").splitlines()
    critical = critical_paths(visible)
    missing = sorted(path for path in critical if path not in tracked)
    dirty_tracked = sorted(line for line in status if not line.startswith("?? "))
    return {
        "ok": not missing and not dirty_tracked,
        "trackedPathCount": len(tracked),
        "worktreeChangeCount": len(status),
        "dirtyTrackedCount": len(dirty_tracked),
        "untrackedCriticalCount": len(missing),
        "dirtyTracked": dirty_tracked,
        "untrackedCritical": missing,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="检查核心代码、测试、文档和批准素材是否已纳入 Git")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = audit()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"tracked={result['trackedPathCount']} "
            f"changes={result['worktreeChangeCount']} "
            f"dirty={result['dirtyTrackedCount']} "
            f"untracked-critical={result['untrackedCriticalCount']}")
        for path in result["untrackedCritical"]:
            print(f"UNTRACKED {path}")
        for entry in result["dirtyTracked"]:
            print(f"DIRTY {entry}")
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
