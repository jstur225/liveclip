import importlib.util
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location("liveclip_skill_sync", Path(__file__).resolve().parents[1]
                                         / "scripts/sync_liveclip_workflow_skill.py")
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


@pytest.fixture
def package(tmp_path):
    project = tmp_path / "project"
    bundle = project / sync.BUNDLE
    (bundle / "references").mkdir(parents=True)
    (project / "_skill_liveclip-workflow.md").write_text(
        "---\nname: liveclip-workflow\ndescription: current workflow\n---\n\ncanonical skill", encoding="utf-8")
    (bundle / "README.md").write_text("architecture", encoding="utf-8")
    (bundle / "references/current.md").write_text("current workflow", encoding="utf-8")
    destination = tmp_path / "runtime/skills/creative/liveclip-workflow"
    return project, destination


def test_check_is_read_only_and_apply_installs_loaders_idempotently(package):
    project, destination = package
    assert not sync.inspect(destination, project)["ok"]
    assert not destination.exists()
    installed = sync.apply(destination, project)
    assert installed["ok"] and installed["updatedFiles"] == 3
    loader = (destination / "SKILL.md").read_text(encoding="utf-8")
    assert str(project / "_skill_liveclip-workflow.md") in loader
    assert "name: liveclip-workflow" in loader
    assert "canonical skill" not in loader
    assert str(project / sync.BUNDLE / "references/current.md") in (
        destination / "references/current.md").read_text(encoding="utf-8")
    assert sync.inspect(destination, project)["ok"]
    assert sync.apply(destination, project)["updatedFiles"] == 0


def test_drift_is_not_copied_back_and_replacement_keeps_original_backup(package):
    project, destination = package
    canonical = (project / "_skill_liveclip-workflow.md").read_bytes()
    sync.apply(destination, project)
    (destination / "SKILL.md").write_text("runtime edit", encoding="utf-8")
    report = sync.inspect(destination, project)
    assert [entry["path"] for entry in report["changes"]] == ["SKILL.md"]
    assert (project / "_skill_liveclip-workflow.md").read_bytes() == canonical
    result = sync.apply(destination, project)
    assert (Path(result["backupDirectory"]) / "before/SKILL.md").read_text() == "runtime edit"
    assert (destination / "SKILL.md").read_bytes() == sync.installed_bytes(
        "SKILL.md", project / "_skill_liveclip-workflow.md")


def test_body_changes_are_read_from_canonical_without_reinstallation(package):
    project, destination = package
    sync.apply(destination, project)
    loader = (destination / "SKILL.md").read_bytes()
    canonical = project / "_skill_liveclip-workflow.md"
    canonical.write_text(canonical.read_text(encoding="utf-8") + "\nnew repair policy", encoding="utf-8")
    reference = project / sync.BUNDLE / "references/current.md"
    reference.write_text("updated current workflow", encoding="utf-8")
    assert sync.inspect(destination, project)["ok"]
    assert sync.apply(destination, project)["updatedFiles"] == 0
    assert (destination / "SKILL.md").read_bytes() == loader
    assert canonical.read_text(encoding="utf-8").endswith("new repair policy")


def test_invalid_canonical_frontmatter_is_rejected_before_install(package):
    project, destination = package
    (project / "_skill_liveclip-workflow.md").write_text("missing metadata", encoding="utf-8")
    with pytest.raises(ValueError, match="frontmatter"):
        sync.apply(destination, project)
    assert not destination.exists()


def test_unknown_files_are_reported_and_never_deleted(package):
    project, destination = package
    sync.apply(destination, project)
    extra = destination / "references/operator-note.md"
    extra.write_text("keep me", encoding="utf-8")
    result = sync.apply(destination, project)
    assert not result["ok"] and result["extraFiles"] == ["references/operator-note.md"]
    assert extra.read_text() == "keep me" and result["updatedFiles"] == 0


def test_wrong_destination_is_rejected_before_any_write(package):
    project, destination = package
    wrong = destination.parent / "other-skill"
    with pytest.raises(ValueError, match="Destination"):
        sync.apply(wrong, project)
    assert not wrong.exists()
