"""Resume summariser: compress the base resume into a ~400-token ResumeSummary via router
task `summarise_resume` (local, thinking on), cached to
profiles/<name>/data/resume_summary.json keyed by the resume file's content hash so it only
ever runs once per resume version. Tailoring/PDF rendering are v2 (parked, see CLAUDE.md).

Reads profiles/<name>/base_resume.md when it exists (multi-user: each profile is its own
candidate), else the vault's Templates/Base resume.md. a profile copy may be a symlink to the
vault file, so for that profile the vault stays the single source of truth (S2 found a stale
copy there once)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pydantic import BaseModel, Field

from jobbot.config import Profile
from jobbot.models.router import Router


class ResumeSummary(BaseModel):
    headline: str = ""
    functions: list[str] = Field(default_factory=list)
    years_total: float = 0
    years_by_function: dict[str, float] = Field(default_factory=dict)
    industries: list[str] = Field(default_factory=list)
    systems: list[str] = Field(default_factory=list)
    top_achievements: list[str] = Field(default_factory=list)
    seniority: str = ""
    education: str = ""
    certifications: list[str] = Field(default_factory=list)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def get_resume_summary(
    profile: Profile, router: Router, vault_path: Path, force: bool = False
) -> ResumeSummary:
    """Reads the profile's base_resume.md (fallback: vault Templates/Base resume.md),
    summarises it once via the router, and caches the result in the profile keyed by the
    file's hash and the prompt version. Returns the cached summary while neither changed."""
    own = profile.dir / "base_resume.md"
    resume_path = own if own.exists() else vault_path / "Templates" / "Base resume.md"
    text = resume_path.read_text()
    file_hash = _hash(text)
    cache_path = profile.data_dir / "resume_summary.json"

    if not force and cache_path.exists():
        cached = json.loads(cache_path.read_text())
        version = router.prompts.get("summarise_resume").version
        if cached.get("hash") == file_hash and cached.get("prompt_version") == version:
            return ResumeSummary.model_validate(cached["summary"])

    result = router.run(task="summarise_resume", payload={"base_resume": text}, schema=ResumeSummary)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {
                "hash": file_hash,
                "model": result.model,
                "prompt_version": result.prompt_version,
                "summary": result.data.model_dump(),
            },
            indent=2,
        )
    )
    return result.data


def _demo() -> None:
    """ponytail self-check: cache hits on an unchanged hash, misses on a changed one."""
    import tempfile
    from dataclasses import dataclass
    from types import SimpleNamespace

    @dataclass
    class _FakeResult:
        data: ResumeSummary
        model: str = "fake"
        prompt_version: int = 1

    class _FakeRouter:
        prompts = SimpleNamespace(get=lambda task: SimpleNamespace(version=1))

        def __init__(self):
            self.calls = 0

        def run(self, *, task, payload, schema):
            self.calls += 1
            assert task == "summarise_resume"
            return _FakeResult(data=ResumeSummary(headline="h", years_total=self.calls))

    with tempfile.TemporaryDirectory() as d:
        vault = Path(d) / "vault"
        (vault / "Templates").mkdir(parents=True)
        prof = Profile(name="x", dir=Path(d) / "profiles" / "x")
        prof.data_dir.mkdir(parents=True)
        (vault / "Templates" / "Base resume.md").write_text("v1")
        router = _FakeRouter()
        s1 = get_resume_summary(prof, router, vault)
        s2 = get_resume_summary(prof, router, vault)
        assert router.calls == 1, "second call with same resume must hit the cache"
        assert s1 == s2
        (vault / "Templates" / "Base resume.md").write_text("v2")
        s3 = get_resume_summary(prof, router, vault)
        assert router.calls == 2, "changed resume hash must re-run the router"
        assert s3.years_total == 2
    print("resume summariser self-check OK")


if __name__ == "__main__":
    _demo()
