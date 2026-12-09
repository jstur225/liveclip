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
    (project / "_skill_liveclip-workflow.md").write_text("canonical skill", encoding="utf-8")
    (bundle / "README.md").write_text("architecture", encoding="utf-8")
    (bundle / "references/current.md").write_text("current workflow", encoding="utf-8")
    destination = tmp_path / "runtime/skills/creative/liveclip-workflow"
    return project, destination


def test_check_is_read_only_and_apply_installs_exact_source_idempotently(package):
    project, destination = package
    assert not sync.inspect(destination, project)["ok"]
    assert not destination.exists()
    installed = sync.apply(destination, project)
    assert installed["ok"] and installed["updatedFiles"] == 3
    assert (destination / "SKILL.md").read_bytes() == (project / "_skill_liveclip-workflow.md").read_bytes()
    assert sync.inspect(destination, project)["ok"]
    assert sync.apply(destination, project)["updatedFiles"] == 0


def test_drift_is_not_copied_back_and_replacement_keeps_original_backup(package):
    project, destination = package
    sync.apply(destination, project)
    (destination / "SKILL.md").write_text("runtime edit", encoding="utf-8")
    report = sync.inspect(destination, project)
    assert [entry["path"] for entry in report["changes"]] == ["SKILL.md"]
    assert (project / "_skill_liveclip-workflow.md").read_text() == "canonical skill"
    result = sync.apply(destination, project)
    assert (Path(result["backupDirectory"]) / "before/SKILL.md").read_text() == "runtime edit"
    assert (destination / "SKILL.md").read_text() == "canonical skill"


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
