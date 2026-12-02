"""Criteria loader: the shared shape used by config/criteria.yaml and every profile's
override (CLAUDE.md: "any future profile uses the same shape")."""

from __future__ import annotations

from pathlib import Path

import pytest

from jobbot.config import CONFIG_DIR, PROFILES_DIR, load_bucket_keywords, load_criteria_config

REAL_CRITERIA_FILES = [
    CONFIG_DIR / "criteria.yaml",
    PROFILES_DIR / "example" / "criteria.yaml",
]


@pytest.mark.parametrize("path", REAL_CRITERIA_FILES, ids=lambda p: p.parent.name)
def test_real_criteria_files_load_and_resolve_a_bucket_set(path: Path):
    criteria = load_criteria_config(path)
    assert criteria.functions  # every real profile lists at least one function bucket
    assert criteria.salary_floor > 0
    keywords = load_bucket_keywords(criteria.functions)
    assert set(keywords) == set(criteria.functions)


def test_example_profile_is_a_software_profile_with_a_pay_target():
    criteria = load_criteria_config(PROFILES_DIR / "example" / "criteria.yaml")
    assert criteria.functions == ["backend", "full_stack", "data_engineering", "cloud_platform"]
    assert criteria.salary_floor == 120_000 and criteria.tc_floor == 200_000
    assert criteria.location.home_base == "" and criteria.location.metros == []
    assert criteria.exclude.no_sponsorship is True
    assert len(criteria.queries) >= 5


def test_relative_vault_path_is_the_bundled_vault():
    from jobbot.config import REPO, Settings, _bootstrap_settings

    assert Settings(vault_path="vault").vault_path == REPO / "vault"
    assert Settings(vault_path="~/v").vault_path == Path.home() / "v"
    assert _bootstrap_settings()["vault_path"] == "vault"  # what a fresh clone ships


def test_load_criteria_config_fills_defaults_from_empty_file(tmp_path: Path):
    empty = tmp_path / "criteria.yaml"
    empty.write_text("")
    criteria = load_criteria_config(empty)
    assert criteria.functions == []
    assert criteria.location.remote == "any"
    assert criteria.keep_if_salary_unknown is True


# --- vault-backed config (the vault is the only copy; config/defaults only seeds it) -----------


def test_config_path_seeds_vault_from_defaults(tmp_path):
    from jobbot.config import DEFAULTS_DIR, config_path

    p = config_path("sources.yaml", tmp_path)
    assert p == tmp_path / "Config" / "sources.yaml"
    assert p.read_text() == (DEFAULTS_DIR / "sources.yaml").read_text()
    p.write_text("blocklist: [Acme]\n")
    assert config_path("sources.yaml", tmp_path).read_text() == "blocklist: [Acme]\n"  # never re-seeded


def test_load_settings_layers_vault_settings_over_bootstrap(tmp_path):
    from jobbot.config import load_settings

    boot = tmp_path / "settings.yaml"
    boot.write_text(f'vault_path: "{tmp_path / "vault"}"\nport: 9000\nscore_threshold: 60\n')
    (tmp_path / "vault" / "Config").mkdir(parents=True)
    (tmp_path / "vault" / "Config" / "settings.yaml").write_text(
        'vault_path: "/elsewhere"\nscore_threshold: 75\nsources: {linkedin: true}\n'
    )
    s = load_settings(boot)
    assert s.port == 9000 and s.score_threshold == 75 and s.sources["linkedin"] is True
    assert s.vault_path == tmp_path / "vault"  # the vault file can't move the vault


def test_live_settings_reloads_when_a_vault_file_changes(tmp_path):
    import os

    from jobbot.config import LiveSettings, Settings, config_path

    live = LiveSettings(Settings(vault_path=tmp_path, score_threshold=60))
    assert live.current().score_threshold == 60
    f = config_path("settings.yaml", tmp_path)
    f.write_text("score_threshold: 80\n")
    os.utime(f, ns=(1, 1))  # force a different mtime even on a coarse filesystem
    assert live.current().score_threshold == 80
    assert live.current().vault_path == tmp_path


def test_profile_init_copies_the_example_criteria_and_local_models(tmp_path):
    from jobbot.config import CONFIG_DIR, REPO, init_profile

    d = init_profile("alex", REPO / "vault", tmp_path)
    assert (d / "criteria.yaml").read_text() == (PROFILES_DIR / "example" / "criteria.yaml").read_text()
    assert (d / "models.yaml").read_text() == (CONFIG_DIR / "models.yaml").read_text()  # local_only
    assert {p.name for p in d.iterdir()} >= {
        "profile.md",
        "screening_answers.md",
        "base_resume.md",
        ".env",
        "data",
    }


@pytest.mark.parametrize("models", ["local", "cloud", "claude-code"])
def test_profile_init_model_choice(tmp_path, models):
    from jobbot.config import MODEL_TEMPLATES, REPO, init_profile, load_models_config

    d = init_profile("alex", REPO / "vault", tmp_path, models=models)
    assert (d / "models.yaml").read_text() == MODEL_TEMPLATES[models].read_text()
    cfg = load_models_config(d / "models.yaml")
    assert cfg.mode == ("local_only" if models == "local" else "cloud")


def test_profile_init_rejects_unknown_models(tmp_path):
    from jobbot.config import REPO, init_profile

    with pytest.raises(ValueError):
        init_profile("alex", REPO / "vault", tmp_path, models="gpt")
