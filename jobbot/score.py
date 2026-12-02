"""Score stage: for every status=filtered posting, router task extract_requirements (thinking
off) then router task score (thinking off). Posting trimmed to title+company+requirements+
first 1500 chars of description before either call (token discipline: see config/models.yaml).
Schema failure retries once inside the router; with no cloud rung in local_only that means the
ladder is exhausted after one retry -> caught here as `score_failed`, never escalated to a
paid model (CLAUDE.md hard rule 1 doesn't apply here, but the $0 budget rule does)."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from jobbot.config import CriteriaConfig
from jobbot.models.router import NeedsHuman, Router
from jobbot.resume import ResumeSummary

POSTING_TEXT_DESC_CHARS = 1500

# Scorer v2 (vault Prompts/Runtime/Scorer.md): fit is capped in code, not just prompted for,
# so the compression fix holds regardless of how well the local model follows the formula.
FIT_CAP_ONE_MISSING = 84
FIT_CAP_TWO_PLUS_MISSING = 69


class PostingExtract(BaseModel):
    """Mirrors vault Prompts/Runtime/Requirements extractor.md's schema. Fields are plain
    `str`, not `Literal`, on purpose: that prompt's enum values (planning/procurement/...)
    predate the software profile and the vault prompt is off-limits to edit (CLAUDE.md) — a
    strict Literal would turn every "other"/software-specific answer into a schema failure."""

    function: str = "other"
    seniority: str = "ic"
    salary_min: float | None = None
    salary_max: float | None = None
    remote: str = "unknown"
    location_us: bool | None = None
    must_have: list[str] = Field(default_factory=list)
    nice_to_have: list[str] = Field(default_factory=list)
    systems: list[str] = Field(default_factory=list)
    years_required: float | None = None
    clearance_required: bool = False
    contract: bool = False
    staffing_agency: bool = False


class MustHave(BaseModel):
    req: str
    status: Literal["met", "partial", "missing"]


class ScoreResult(BaseModel):
    fit: int
    confidence: float = 1.0
    reasons: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    red_flags: list[str] = Field(default_factory=list)
    must_haves: list[MustHave] = Field(default_factory=list)


_TRAILING_ARTEFACT_RE = re.compile(r"[.;\s]+$")


def _clean_reason(s: str) -> str:
    """Strip the trailing ".;" artefacts the local model sometimes appends, at the scorer's
    output boundary so every consumer (digest, dashboard, CSV export) sees clean strings."""
    return _TRAILING_ARTEFACT_RE.sub("", s.strip())


def trim_posting_text(
    *, title: str | None, company: str | None, requirements: str | None, description: str | None
) -> str:
    """title + company + requirements + first 1,500 chars of description, never the raw page."""
    head = "\n".join(p for p in (title, company, requirements) if p)
    return f"{head}\n{(description or '')[:POSTING_TEXT_DESC_CHARS]}".strip()


@dataclass
class ScoringStats:
    scored: int = 0
    queued: int = 0
    below_threshold: int = 0
    score_failed: int = 0
    errors: list[str] = field(default_factory=list)
    fits: list[int] = field(default_factory=list)  # every fit computed this call, for --histogram


def score_posting(
    router: Router,
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    resume_summary: ResumeSummary,
    criteria: CriteriaConfig,
    score_threshold: int,
    stats: ScoringStats,
) -> None:
    posting_text = trim_posting_text(
        title=row["title"],
        company=row["company"],
        requirements=row["requirements"],
        description=row["description"],
    )

    def fail(e: Exception) -> None:
        conn.execute(
            "UPDATE postings SET status='score_failed', reason=? WHERE id=?", (str(e)[:500], row["id"])
        )
        stats.score_failed += 1

    try:
        extract = router.run(
            task="extract_requirements",
            payload={
                "title": row["title"] or "",
                "company": row["company"] or "",
                "location": row["location"] or "",
                "posting_text": posting_text,
            },
            schema=PostingExtract,
            thinking=False,
        ).data
    except NeedsHuman as e:
        fail(e)
        return

    try:
        scored = router.run(
            task="score",
            payload={
                "salary_floor": str(criteria.salary_floor),
                "resume_summary": json.dumps(resume_summary.model_dump()),
                "posting_extract": json.dumps(extract.model_dump()),
                "posting_text": posting_text,
            },
            schema=ScoreResult,
            thinking=False,
        )
    except NeedsHuman as e:
        fail(e)
        return

    fit = scored.data
    fit.reasons = [_clean_reason(r) for r in fit.reasons if _clean_reason(r)]
    fit.gaps = [_clean_reason(g) for g in fit.gaps if _clean_reason(g)]
    missing = sum(1 for mh in fit.must_haves if mh.status == "missing")
    if missing >= 2:
        fit.fit = min(fit.fit, FIT_CAP_TWO_PLUS_MISSING)
    elif missing == 1:
        fit.fit = min(fit.fit, FIT_CAP_ONE_MISSING)

    if row["salary_min"] is None and row["salary_max"] is None and (extract.salary_min or extract.salary_max):
        conn.execute(
            "UPDATE postings SET salary_min=?, salary_max=? WHERE id=?",
            (extract.salary_min, extract.salary_max, row["id"]),
        )

    conn.execute(
        "INSERT INTO scores (posting_id, model, prompt_version, fit, function, seniority, reasons,"
        " gaps, red_flags, must_haves, scored_at, tokens_in, tokens_out)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), ?, ?)"
        " ON CONFLICT (posting_id, model, prompt_version) DO UPDATE SET fit=excluded.fit,"
        " function=excluded.function, seniority=excluded.seniority, reasons=excluded.reasons,"
        " gaps=excluded.gaps, red_flags=excluded.red_flags, must_haves=excluded.must_haves,"
        " scored_at=excluded.scored_at, tokens_in=excluded.tokens_in, tokens_out=excluded.tokens_out",
        (
            row["id"],
            scored.model,
            scored.prompt_version,
            fit.fit,
            extract.function,
            extract.seniority,
            json.dumps(fit.reasons),
            json.dumps(fit.gaps),
            json.dumps(fit.red_flags),
            json.dumps([mh.model_dump() for mh in fit.must_haves]),
            scored.tokens_in,
            scored.tokens_out,
        ),
    )
    new_status = "queued" if fit.fit >= score_threshold else "below_threshold"
    conn.execute(
        "UPDATE postings SET status=?, function=?, seniority=? WHERE id=?",
        (new_status, extract.function, extract.seniority, row["id"]),
    )
    stats.scored += 1
    stats.queued += new_status == "queued"
    stats.below_threshold += new_status == "below_threshold"
    stats.fits.append(fit.fit)


def fit_histogram(fits: list[int]) -> list[str]:
    """Bucket fit scores into 0-9, 10-19, ..., 90-100 and render as text bars."""
    buckets = [0] * 10
    for f in fits:
        buckets[min(f, 99) // 10] += 1  # a fit of exactly 100 lands in the 90-100 bucket
    width = max(buckets, default=0)
    lines = []
    for i, n in enumerate(buckets):
        lo, hi = i * 10, 100 if i == 9 else i * 10 + 9
        bar = "#" * (n * 40 // width) if width else ""
        lines.append(f"{lo:>3}-{hi:<3} {n:>4}  {bar}")
    return lines


def run_scoring(
    conn: sqlite3.Connection,
    router: Router,
    resume_summary: ResumeSummary,
    criteria: CriteriaConfig,
    score_threshold: int,
    limit: int | None = None,
) -> ScoringStats:
    # Anything never scored (status=filtered) gets scored. Anything already queued/
    # below_threshold gets *re*-scored too, but only if its latest score predates the runtime
    # prompt's current version - a version bump (e.g. Scorer.md v1 -> v2) means the old fit
    # numbers were computed under a different rubric and shouldn't just sit there stale
    # (CLAUDE.md: "never re-run a stage on a posting that already has a result for the same
    # (model, prompt_version)" implies the converse - a *different* prompt_version does rerun).
    version = router.prompts.get("score").version
    query = (
        "SELECT p.* FROM postings p WHERE p.status = 'filtered' OR (p.status IN"
        " ('queued', 'below_threshold') AND NOT EXISTS (SELECT 1 FROM scores s"
        " WHERE s.posting_id = p.id AND s.prompt_version = ?))"
        # pay first (listed top of range, unknown last) so `--limit N` spends model calls on
        # the best-paying postings; then oldest first
        " ORDER BY COALESCE(p.salary_max, p.salary_min) IS NULL, COALESCE(p.salary_max, p.salary_min) DESC,"
        " p.discovered_at"
    )
    params: list[object] = [version]
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(query, params).fetchall()
    stats = ScoringStats()
    total = len(rows)
    start = time.monotonic()
    for i, row in enumerate(rows, start=1):
        score_posting(router, conn, row, resume_summary, criteria, score_threshold, stats)
        if i % 10 == 0 or i == total:
            elapsed = time.monotonic() - start
            remaining = total - i
            eta = ""
            if elapsed > 0 and remaining > 0:
                eta_min = round(elapsed / i * remaining / 60)
                eta = f"  (~{eta_min} min left)"
            print(
                f"scoring {i}/{total}  queued={stats.queued} below={stats.below_threshold}"
                f" failed={stats.score_failed}{eta}",
                flush=True,
            )
    return stats
