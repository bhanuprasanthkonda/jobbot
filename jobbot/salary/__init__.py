"""Salary estimates (levels.fyi, H-1B LCA fallback) for queued postings, listed salary or not.
Tier 0 only - HTTP fetch + parsing + SQLite, no LLM call (CLAUDE.md: salary parsing is Tier 0
"if it can be a regex or a lookup, it is not an LLM call").

Only ever runs for postings that already reached `queued` (post-scoring) - never the whole
discovered set. Estimates are cached by (company, level), not by posting, and are advisory
only: `jobbot.filter` decides `salary_below_min` from the posting's own text before scoring
ever happens, so it can never see an estimate anyway (fill_estimates only ever writes rows for
postings already past that stage). Estimates exist purely to inform the dashboard and digest;
nothing in filter or scoring reads them.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from jobbot.salary import base, h1b, levelsfyi


@dataclass
class BackfillStats:
    looked_up: int = 0
    found: int = 0
    cached_hit: int = 0
    skipped_recent_miss: int = 0
    skipped_no_family: int = 0


@dataclass
class Coverage:
    total: int
    listed: int
    estimated: int
    unknown: int
    levels_range: int = 0  # queued postings (listed or not) that have a levels.fyi range

    def _pct(self, n: int) -> float:
        return 100 * n / self.total if self.total else 0.0

    @property
    def listed_pct(self) -> float:
        return self._pct(self.listed)

    @property
    def estimated_pct(self) -> float:
        return self._pct(self.estimated)

    @property
    def unknown_pct(self) -> float:
        return self._pct(self.unknown)


def _cache_key(company: str, title: str, seniority: str) -> tuple[str, str] | None:
    family = levelsfyi.primary_family(title)
    if family is None:
        return None
    return base.company_slug(company), base.title_key(family, seniority)


def estimate_for(conn: sqlite3.Connection, posting_id: int) -> base.SalaryEstimate | None:
    """Cached estimate for one posting, recomputed from its (company, title, seniority) -
    there's no posting_id column on salary_estimates since the estimate is really about the
    (company, level) pair, shared by every posting at that company/level."""
    row = conn.execute(
        "SELECT company, title, seniority FROM postings WHERE id = ?", (posting_id,)
    ).fetchone()
    if row is None:
        return None
    key = _cache_key(row["company"] or "", row["title"] or "", row["seniority"] or "ic")
    if key is None:
        return None
    return base.get_cached(conn, *key)


def pay_value(salary_min: int | None, salary_max: int | None, est: base.SalaryEstimate | None) -> int | None:
    """One yearly number to rank by (pay-first ranking): the higher of the posting's listed top
    (max, else min) and the estimate's midpoint (levels.fyi TC/base range or H-1B median).
    None when nothing is known. Ranking only - the filter stage never reads estimates."""
    known = [n for n in (salary_max or salary_min, (est.low + est.high) // 2 if est else None) if n]
    return max(known) if known else None


def pay_for(conn: sqlite3.Connection, row: sqlite3.Row) -> int | None:
    return pay_value(row["salary_min"], row["salary_max"], estimate_for(conn, row["id"]))


def fill_estimates(conn: sqlite3.Connection, *, limit: int | None = None) -> BackfillStats:
    """For every queued posting (listed salary or not - the dashboard shows the levels.fyi
    range next to a listed salary too): skip if a fresh cache entry already covers its
    (company, level); otherwise try levels.fyi then the H-1B LCA fallback, and cache whatever
    comes back - including "nothing found", so a company/level with no data isn't re-hit
    every run (spec: max 1 lookup per (company, level) per month). `limit` caps live lookups
    (not postings): the rest are picked up by the next run."""
    stats = BackfillStats()
    levels_provider = levelsfyi.LevelsFyiProvider()
    lca_provider = h1b.H1BLcaProvider(conn)
    rows = conn.execute(
        "SELECT id, company, title, seniority, location FROM postings WHERE status = 'queued' ORDER BY id"
    ).fetchall()
    for row in rows:
        if limit is not None and stats.looked_up >= limit:
            break
        company, title = row["company"] or "", row["title"] or ""
        seniority = row["seniority"] or "ic"
        key = _cache_key(company, title, seniority)
        if key is None:
            stats.skipped_no_family += 1
            continue
        slug, tkey = key
        if base.get_cached(conn, slug, tkey) is not None:
            stats.cached_hit += 1
            continue
        if base.is_cache_fresh(conn, slug, tkey):
            stats.skipped_recent_miss += 1
            continue
        stats.looked_up += 1
        result = levels_provider.lookup(
            company=company, title=title, seniority=seniority, location=row["location"]
        )
        source = levels_provider.name
        if result is None:
            result = lca_provider.lookup(company=company, title=title, seniority=seniority, location=None)
            source = lca_provider.name
        base.store_result(conn, slug, tkey, result, source)
        stats.found += result is not None
    return stats


def retry_h1b(conn: sqlite3.Connection, lca_provider: h1b.H1BLcaProvider | None = None) -> BackfillStats:
    """Re-runs *only* the H-1B matcher over every cached (company, level) whose estimate came
    from the H-1B fallback - misses (kind='none', after levels.fyi had nothing too) and hits
    alike, so a hit the old substring matcher got wrong is corrected. No network, no
    levels.fyi call, and the 30-day window is ignored: this exists to pick up a matcher or
    LCA-data change (`backfill --retry-misses h1b`). A hit that no longer matches becomes a
    cached miss; levels.fyi rows are never touched."""
    stats = BackfillStats()
    lca_provider = lca_provider or h1b.H1BLcaProvider(conn)
    seen: set[tuple[str, str]] = set()
    for row in conn.execute(
        "SELECT company, title, seniority FROM postings WHERE status = 'queued' ORDER BY id"
    ).fetchall():
        company, title = row["company"] or "", row["title"] or ""
        seniority = row["seniority"] or "ic"
        key = _cache_key(company, title, seniority)
        if key is None or key in seen:
            continue
        seen.add(key)
        if not conn.execute(
            "SELECT 1 FROM salary_estimates WHERE company_slug = ? AND title_key = ? AND source = ?",
            (*key, lca_provider.name),
        ).fetchone():
            continue
        stats.looked_up += 1
        result = lca_provider.lookup(company=company, title=title, seniority=seniority, location=None)
        base.store_result(conn, *key, result, lca_provider.name)
        stats.found += result is not None
    return stats


def coverage(conn: sqlite3.Connection) -> Coverage:
    """% of queued postings with a listed salary / an estimate only / neither. `levels_range`
    is a separate count - postings that have a levels.fyi range whether or not they list a
    salary - so listed/estimated/unknown keep summing to total."""
    rows = conn.execute("SELECT id, salary_min, salary_max FROM postings WHERE status = 'queued'").fetchall()
    listed = estimated = levels_range = 0
    for r in rows:
        est = estimate_for(conn, r["id"])
        is_listed = r["salary_min"] is not None or r["salary_max"] is not None
        listed += is_listed
        estimated += bool(est) and not is_listed
        levels_range += bool(est) and est.source == levelsfyi.LevelsFyiProvider.name
    return Coverage(
        total=len(rows),
        listed=listed,
        estimated=estimated,
        unknown=len(rows) - listed - estimated,
        levels_range=levels_range,
    )
