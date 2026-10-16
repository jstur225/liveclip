from pipeline import config


def test_project_feishu_identity_wins_over_parent_generic_environment(monkeypatch):
    monkeypatch.setenv("FEISHU_APP_ID", "cli_parent_hermes")

    assert config.liveclip_setting(
        "FEISHU_APP_ID", {"FEISHU_APP_ID": "cli_liveclip_base"}
    ) == "cli_liveclip_base"


def test_explicit_liveclip_identity_is_the_highest_priority(monkeypatch):
    monkeypatch.setenv("FEISHU_APP_ID", "cli_parent_hermes")
    monkeypatch.setenv("LIVECLIP_FEISHU_APP_ID", "cli_explicit_liveclip")

    assert config.liveclip_setting(
        "FEISHU_APP_ID", {"FEISHU_APP_ID": "cli_file_liveclip"}
    ) == "cli_explicit_liveclip"


def test_blank_project_identity_does_not_fall_back_to_parent(monkeypatch):
    monkeypatch.setenv("FEISHU_APP_ID", "cli_parent_hermes")

    assert config.liveclip_setting("FEISHU_APP_ID", {"FEISHU_APP_ID": ""}) == ""
