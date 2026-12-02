"""Shared salary-provider primitives: the SalaryEstimate shape, the Provider contract, name
normalisation, and the `salary_estimates` cache (30-day TTL, keyed by (company_slug,
title_key) - see jobbot/migrations/020_salary_estimates.sql for why it's keyed that way, not
by posting_id)."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from pydantic import BaseModel

CACHE_TTL_DAYS = 30  # also doubles as "max 1 lookup per (company, level) per month"


class SalaryEstimate(BaseModel):
    low: int
    high: int
    kind: Literal["base", "total"]
    source: str
    url: str | None = None
    fetched_at: str  # ISO 8601, UTC
    note: str | None = None  # tooltip text, e.g. the H-1B median's filing count / "all levels"


class Provider(Protocol):
    name: str

    def lookup(
        self, *, company: str, title: str, seniority: str, location: str | None
    ) -> SalaryEstimate | None: ...


# Same suffix-stripping idea as jobbot/cli.py's ATS `_slug_candidates` (a company slug is a
# company slug), plus "labs" which levels.fyi company names drop more often than ATS slugs do,
# plus the legal forms DOL LCA employer names carry ("TOAST, INC.", "INFOSYS LIMITED",
# "ACME LLP"). Stripped repeatedly, so "FOO GROUP INC" -> "foo".
_SUFFIXES = (
    " inc", " incorporated", " llc", " llp", " lp", " pllc", " pc", " pbc", " corp", " corporation",
    " co", " company", " group", " holdings", " ltd", " limited", " plc", " labs",
)  # fmt: skip
# "MAPLEBEAR INC. D/B/A INSTACART" / "ACME LLC DBA ACME LABS" / "X F/K/A Y": the legal name is
# what comes first, so everything from the marker on goes (checked before punctuation is stripped).
_DBA_RE = re.compile(r"\s+(?:d/b/a|dba|doing business as|f/k/a|fka|a/k/a|aka)\b.*$")


def company_slug_candidates(name: str) -> list[str]:
    """[joined, hyphenated] slug guesses, suffix stripped. Deliberately excludes the
    ATS-style "first word only" candidate cli.py also tries: a wrong ATS guess just yields
    zero jobs and probing moves on, but a wrong levels.fyi company slug can return real salary
    data for a *different* company, which is worse than no estimate at all."""
    stripped = re.sub(r"[^a-z0-9\s-]", "", _DBA_RE.sub("", name.lower())).strip()
    changed = True
    while changed:
        changed = False
        for suffix in _SUFFIXES:
            if stripped.endswith(suffix) and stripped[: -len(suffix)].strip():
                stripped, changed = stripped[: -len(suffix)].strip(), True
    words = stripped.split()
    if not words:
        return []
    candidates = ["".join(words), "-".join(words)]
    seen: list[str] = []
    for c in candidates:
        if c not in seen:
            seen.append(c)
    return seen


def company_slug(name: str) -> str:
    """The single slug used as the cache key - the first (most-likely) candidate. Which
    candidate actually resolved live is an implementation detail of the provider; the cache
    only needs one stable key per company."""
    candidates = company_slug_candidates(name)
    return candidates[0] if candidates else re.sub(r"\s+", "-", name.lower().strip())


def title_key(family: str, seniority: str) -> str:
    return f"{family}:{seniority}"


def normalise_text(s: str) -> str:
    """Lossy normalisation for fuzzy matching (H-1B LCA employer/title matching against
    real-world posting text): lowercase, alnum + spaces only, collapsed whitespace."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", "", s.lower())).strip()


def _parse_dt(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def is_cache_fresh(conn: sqlite3.Connection, company_slug_: str, title_key_: str) -> bool:
    """True if *any* row exists (including a cached 'none' miss) within the TTL - used to
    gate live lookups regardless of whether the last attempt found data."""
    row = conn.execute(
        "SELECT fetched_at FROM salary_estimates WHERE company_slug = ? AND title_key = ?",
        (company_slug_, title_key_),
    ).fetchone()
    if row is None:
        return False
    return (datetime.now(UTC) - _parse_dt(row["fetched_at"])) <= timedelta(days=CACHE_TTL_DAYS)


def get_cached(conn: sqlite3.Connection, company_slug_: str, title_key_: str) -> SalaryEstimate | None:
    """A fresh, real (non-'none') cached estimate, or None."""
    row = conn.execute(
        "SELECT low, high, kind, source, url, fetched_at, note FROM salary_estimates"
        " WHERE company_slug = ? AND title_key = ? AND kind != 'none'",
        (company_slug_, title_key_),
    ).fetchone()
    if row is None or not is_cache_fresh(conn, company_slug_, title_key_):
        return None
    return SalaryEstimate(**dict(row))


def store_result(
    conn: sqlite3.Connection,
    company_slug_: str,
    title_key_: str,
    result: SalaryEstimate | None,
    source: str,
) -> None:
    """Upserts the cache row - a miss is stored as kind='none' so it counts toward the
    30-day/1-lookup budget just like a hit does."""
    low = result.low if result else None
    high = result.high if result else None
    kind = result.kind if result else "none"
    src = result.source if result else source
    url = result.url if result else None
    note = result.note if result else None
    conn.execute(
        "INSERT INTO salary_estimates"
        " (company_slug, title_key, low, high, kind, source, url, note, fetched_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))"
        " ON CONFLICT(company_slug, title_key) DO UPDATE SET low=excluded.low, high=excluded.high,"
        " kind=excluded.kind, source=excluded.source, url=excluded.url, note=excluded.note,"
        " fetched_at=excluded.fetched_at",
        (company_slug_, title_key_, low, high, kind, src, url, note),
    )
