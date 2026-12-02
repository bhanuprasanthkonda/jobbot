"""Shared fixtures: a fake vault with two runtime prompts, an in-memory DB, fake providers."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from jobbot import db
from jobbot.models.prompts import PromptStore
from jobbot.models.providers import Completion, ProviderError

SCORER_MD = """---
version: 3
tier: [local, haiku]
schema: ScoreResult
---
> **Sent by:** `jobbot/score.py`
> **Never paste this manually** — the router loads it.

You are a strict recruiter. JSON only.

Return {"fit": 0-100, "confidence": 0.0-1.0}

Candidate summary:
{{resume_summary}}

Posting text (trimmed):
{{posting_text}}
"""

EXTRACT_MD = """---
version: 1
tier: [local]
schema: PostingExtract
---
> note line

Extract facts. Title: {{title}}
"""


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    d = tmp_path / "vault" / "Prompts" / "Runtime"
    d.mkdir(parents=True)
    (d / "Scorer.md").write_text(SCORER_MD)
    (d / "Requirements extractor.md").write_text(EXTRACT_MD)
    return tmp_path / "vault"


@pytest.fixture
def prompts(vault: Path) -> PromptStore:
    return PromptStore(vault, fallback=None)  # only the fixture prompts, not the bundled ones


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "t.db")
    db.migrate(c)
    return c


@dataclass
class FakeProvider:
    """Scripted replies: each call pops the next item; a str is returned as text, an
    Exception is raised. Records every call for assertions."""

    replies: list = field(default_factory=list)
    calls: list[dict] = field(default_factory=list)

    def complete(self, **kw) -> Completion:
        self.calls.append(kw)
        if not self.replies:
            raise ProviderError("fake: no scripted reply")
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return Completion(text=r, tokens_in=100, tokens_out=20, model=kw["model"])


@pytest.fixture(autouse=True)
def alerts(monkeypatch) -> list[tuple[str, str]]:
    """No real macOS notification / window activation from a test: (title, message) recorded."""
    from jobbot.apply import handoff

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(handoff, "desktop_alert", lambda title, msg, *a, **kw: calls.append((title, msg)))
    return calls
