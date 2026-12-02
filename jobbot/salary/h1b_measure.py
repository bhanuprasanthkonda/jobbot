"""Read-only report: of the queued postings' (company, level) pairs that levels.fyi has no
estimate for, how many does the H-1B fallback price - the old substring matcher vs the current
one - against whatever `lca_salaries` currently holds. Never writes, never touches the network:

    uv run python -m jobbot.salary.h1b_measure /path/to/jobbot.db      # opened mode=ro
    uv run python -m jobbot.salary.h1b_measure 'file:/path/jobbot.db?mode=ro&immutable=1'
"""

from __future__ import annotations

import sqlite3
import sys

from jobbot.salary import _cache_key, h1b
from jobbot.salary.base import company_slug, normalise_text


def legacy_lookup(conn: sqlite3.Connection, company: str, title: str) -> int | None:
    """The matcher this module replaced (exact normalised title, else a bidirectional LIKE
    substring against the same employer's filings), kept only to measure against."""
    employer, job_title = company_slug(company), normalise_text(title)
    row = (
        conn.execute(
            "SELECT median_base FROM lca_salaries WHERE employer_key = ? AND job_title_key = ?",
            (employer, job_title),
        ).fetchone()
        or conn.execute(
            "SELECT median_base FROM lca_salaries WHERE employer_key = ?"
            " AND (? LIKE '%' || job_title_key || '%' OR job_title_key LIKE '%' || ? || '%')"
            " ORDER BY n DESC LIMIT 1",
            (employer, job_title, job_title),
        ).fetchone()
    )
    return row["median_base"] if row else None


def open_readonly(db: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db if db.startswith("file:") else f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def measure(conn: sqlite3.Connection, examples: int = 10) -> str:
    """Report text. A "miss" is a queued (company, level) group with no levels.fyi estimate."""
    provider = h1b.H1BLcaProvider(conn)
    groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for r in conn.execute(
        "SELECT id, company, title, seniority FROM postings WHERE status = 'queued' ORDER BY id"
    ):
        key = _cache_key(r["company"] or "", r["title"] or "", r["seniority"] or "ic")
        if key:
            groups.setdefault(key, []).append(r)
    levels_hits = {
        (r[0], r[1])
        for r in conn.execute(
            "SELECT company_slug, title_key FROM salary_estimates"
            " WHERE source = 'levels.fyi' AND kind != 'none'"
        )
    }
    misses = {k: v for k, v in groups.items() if k not in levels_hits}
    before = after = before_p = after_p = 0
    shown: list[str] = []
    covered: list[str] = []  # groups levels.fyi already prices: sanity-check material only
    for key, rows in groups.items():
        first = rows[0]
        company, title, sen = first["company"], first["title"], first["seniority"] or "ic"
        old = legacy_lookup(conn, company, title)
        m = provider.match(company=company, title=title, seniority=sen)
        line = None
        if m is not None:
            line = (
                f"  {company} | {title!r} -> {m.family}, {m.level}{' (all levels)' if m.all_levels else ''},"
                f" median ${m.median:,}, n={m.n}, filed as {m.titles[:3]}"
                f"{'' if old is None else f' [old matcher: ${old:,}]'}"
            )
        if key not in misses:
            if line:
                covered.append(line)
            continue
        before += old is not None
        before_p += len(rows) * (old is not None)
        after += m is not None
        after_p += len(rows) * (m is not None)
        if line:
            shown.append(line)
    extra = covered[: max(0, examples - len(shown))]
    return "\n".join(
        [
            f"queued (company, level) groups with a levels.fyi family: {len(groups)}"
            f" ({sum(map(len, groups.values()))} postings); levels.fyi has {len(groups) - len(misses)}",
            f"misses (no levels.fyi estimate): {len(misses)} groups"
            f" ({sum(map(len, misses.values()))} postings)",
            f"H-1B before (substring matcher): {before} groups / {before_p} postings priced",
            f"H-1B after  (family + level)   : {after} groups / {after_p} postings priced",
            "new matches on misses (company | posting title -> family, level, median, n, filed titles):",
            *shown[:examples],
            *(
                ["also matches on groups levels.fyi already prices (not counted above):", *extra]
                if extra
                else []
            ),
        ]
    )


if __name__ == "__main__":
    print(measure(open_readonly(sys.argv[1])))
