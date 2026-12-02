"""Resume summariser: reads profiles/<name>/base_resume.md when present (each profile is its
own candidate), else the vault's Templates/Base resume.md; cache keyed by the content hash."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from jobbot.config import Profile
from jobbot.resume import ResumeSummary, get_resume_summary


@dataclass
class _FakeResult:
    data: ResumeSummary
    model: str = "qwen"
    prompt_version: int = 1


class _FakeRouter:
    def __init__(self, summaries: list[ResumeSummary], version: int = 1):
        self.prompts = SimpleNamespace(get=lambda task: SimpleNamespace(version=version))
        self.summaries = list(summaries)
        self.calls: list[dict] = []

    def run(self, *, task, payload, schema):
        self.calls.append({"task": task, "payload": payload, "schema": schema})
        return _FakeResult(data=self.summaries[len(self.calls) - 1])


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    d = tmp_path / "vault"
    (d / "Templates").mkdir(parents=True)
    (d / "Templates" / "Base resume.md").write_text("# Base resume\nSoftware engineer, 6 years Python.")
    return d


@pytest.fixture
def profile(tmp_path: Path) -> Profile:
    d = tmp_path / "profiles" / "alice"
    d.mkdir(parents=True)
    (d / "data").mkdir()
    return Profile(name="alice", dir=d)


def test_get_resume_summary_calls_router_and_caches(profile, vault):
    summary = ResumeSummary(headline="Software engineer", years_total=6)
    router = _FakeRouter([summary])

    result = get_resume_summary(profile, router, vault)

    assert result == summary
    assert router.calls[0]["task"] == "summarise_resume"
    assert "base_resume" in router.calls[0]["payload"]
    cache_path = profile.data_dir / "resume_summary.json"
    assert cache_path.exists()


def test_get_resume_summary_second_call_hits_cache_not_router(profile, vault):
    summary = ResumeSummary(headline="Software engineer", years_total=6)
    router = _FakeRouter([summary, ResumeSummary(headline="should not be used")])

    first = get_resume_summary(profile, router, vault)
    second = get_resume_summary(profile, router, vault)

    assert len(router.calls) == 1  # second call was a cache hit, router never ran again
    assert first == second == summary


def test_get_resume_summary_reruns_when_vault_resume_changes(profile, vault):
    v1 = ResumeSummary(headline="v1", years_total=6)
    v2 = ResumeSummary(headline="v2", years_total=7)
    router = _FakeRouter([v1, v2])

    first = get_resume_summary(profile, router, vault)
    (vault / "Templates" / "Base resume.md").write_text("# Base resume\nSoftware engineer, 7 years Python.")
    second = get_resume_summary(profile, router, vault)

    assert len(router.calls) == 2
    assert first == v1 and second == v2


def test_get_resume_summary_force_bypasses_cache(profile, vault):
    v1 = ResumeSummary(headline="v1")
    v2 = ResumeSummary(headline="v2")
    router = _FakeRouter([v1, v2])

    get_resume_summary(profile, router, vault)
    forced = get_resume_summary(profile, router, vault, force=True)

    assert len(router.calls) == 2
    assert forced == v2


def test_get_resume_summary_prefers_profile_local_copy(profile, vault):
    # multi-user: a second profile (bob) has its own base_resume.md and must never be scored
    # against the vault's (alice's) resume; the vault is only the fallback when the copy is absent
    (profile.dir / "base_resume.md").write_text("# Base resume\nSupply chain analyst, 4 years.")
    summary = ResumeSummary(headline="from profile", years_total=4)
    router = _FakeRouter([summary])

    result = get_resume_summary(profile, router, vault)

    assert result == summary
    assert "Supply chain analyst" in router.calls[0]["payload"]["base_resume"]


def test_get_resume_summary_reruns_when_prompt_version_changes(profile, vault):
    get_resume_summary(profile, _FakeRouter([ResumeSummary(headline="old")]), vault)
    router = _FakeRouter([ResumeSummary(headline="new")], version=2)
    assert get_resume_summary(profile, router, vault).headline == "new"
    assert len(router.calls) == 1
