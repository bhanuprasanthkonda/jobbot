from pathlib import Path

import pytest

from jobbot.models.prompts import MissingPrompt, PromptStore, parse_prompt


def test_frontmatter_and_blockquote_stripping(prompts: PromptStore):
    p = prompts.get("score")
    assert p.version == 3
    assert p.tier == ["local", "haiku"]
    assert p.schema == "ScoreResult"
    assert p.body.startswith("You are a strict recruiter.")
    assert ">" not in p.body.split("\n")[0]
    assert p.variables == ["resume_summary", "posting_text"]


def test_render_and_missing_variable(prompts: PromptStore):
    p = prompts.get("score")
    out = p.render({"resume_summary": "SUM", "posting_text": "POST"})
    assert "SUM" in out and "POST" in out and "{{" not in out
    with pytest.raises(KeyError):
        p.render({"resume_summary": "SUM"})


def test_split_static(prompts: PromptStore):
    static, tail = prompts.get("score").split_static()
    assert static.startswith("You are a strict recruiter.") and "{{" not in static
    assert tail.startswith("{{resume_summary}}")


def test_missing_prompt_and_reload(vault: Path, prompts: PromptStore):
    with pytest.raises(MissingPrompt):
        prompts.get("tailor_resume")
    (vault / "Prompts" / "Runtime" / "Tailor.md").write_text("---\nversion: 9\n---\nTailor {{x}}\n")
    prompts.reload()
    assert prompts.get("tailor_resume").version == 9


def test_parse_requires_frontmatter():
    with pytest.raises(ValueError):
        parse_prompt("x", "no frontmatter here")


def test_bundled_prompts_fill_what_the_vault_lacks(vault: Path):
    from jobbot.models.prompts import BUNDLED_DIR, PROMPT_FILES

    store = PromptStore(vault)
    assert store.get("score").version == 3  # the vault's own Scorer.md wins
    assert store.get("tailor_resume").body  # not in the fixture vault: bundled copy
    assert set(store.tasks()) == set(PROMPT_FILES)  # every task has a bundled prompt
    assert BUNDLED_DIR.is_dir()
