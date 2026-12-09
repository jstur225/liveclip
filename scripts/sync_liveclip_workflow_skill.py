"""Check or install the repository-owned Hermes LiveClip skill, one way only."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from datetime import datetime
import uuid

PROJECT = Path(__file__).resolve().parents[1]
BUNDLE = Path("references/hermes-liveclip-workflow")


def sources(project=PROJECT):
    project = Path(project).resolve()
    bundle = project / BUNDLE
    files = {"SKILL.md": project / "_skill_liveclip-workflow.md"}
    for path in sorted(bundle.rglob("*")):
        if path.is_file() and path.suffix in {".md", ".py"} and "__pycache__" not in path.parts:
            files[path.relative_to(bundle).as_posix()] = path
    if "README.md" not in files or not files["SKILL.md"].is_file():
        raise ValueError("Missing repository skill source or architecture README")
    for path in files.values():
        if not path.resolve().is_relative_to(project):
            raise ValueError("Skill source escapes the project")
    return files


def destination_root(destination):
    requested = Path(destination).absolute()
    resolved = requested.resolve()
    if (requested.is_symlink() or resolved.name.lower() != "liveclip-workflow"
            or resolved.parent.name.lower() != "creative"
            or resolved.parent.parent.name.lower() != "skills"):
        raise ValueError("Destination must be the explicit skills/creative/liveclip-workflow directory")
    return resolved


def _target(root, name):
    path = root / name
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"Managed destination escapes the skill directory: {name}")
    return path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inspect(destination, project=PROJECT):
    root = destination_root(destination)
    expected = sources(project)
    changes = []
    for name, source in expected.items():
        target = _target(root, name)
        data = source.read_bytes()
        if not target.is_file() or target.read_bytes() != data:
            changes.append({"path": name, "status": "changed" if target.exists() else "missing",
                            "sourceSha256": digest(data),
                            "installedSha256": digest(target.read_bytes()) if target.is_file() else None})
    extras = sorted(path.relative_to(root).as_posix() for path in root.rglob("*")
                    if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
                    and path.relative_to(root).as_posix() not in expected) if root.exists() else []
    return {"ok": not changes and not extras, "destination": str(root), "managedFiles": len(expected),
            "changes": changes, "extraFiles": extras}


def apply(destination, project=PROJECT):
    root = destination_root(destination)
    expected = sources(project)
    before = inspect(root, project)
    # Read and check every destination before touching any file.
    replacements = [(entry["path"], expected[entry["path"]].read_bytes()) for entry in before["changes"]]
    backup = None
    if replacements:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        backup = Path(project).resolve() / "artifacts" / "hermes-skill-sync" / stamp
        backup.mkdir(parents=True)
        for name, _ in replacements:
            target = _target(root, name)
            if target.is_file():
                saved = backup / "before" / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_bytes(target.read_bytes())
        (backup / "manifest.json").write_text(json.dumps(before, ensure_ascii=False, indent=2), encoding="utf-8")
        for name, data in replacements:
            target = _target(root, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix=".liveclip-sync-", dir=target.parent)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                os.replace(temporary, target)
            finally:
                Path(temporary).unlink(missing_ok=True)
    result = inspect(root, project)
    result.update(updatedFiles=len(replacements), backupDirectory=str(backup) if backup else None)
    return result


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = apply(args.destination) if args.apply else inspect(args.destination)
    except (OSError, ValueError) as error:
        result = {"ok": False, "error": str(error)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
