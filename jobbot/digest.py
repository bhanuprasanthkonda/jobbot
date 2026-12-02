"""Digest writer: `jobbot digest` writes <vault>/Jobs/<profile>/YYYY-MM-DD.md (+ _latest.md).
No LLM call - pure SQL + string templating over the already-scored DB.

Idempotent by construction: every number and row in the file is derived from the current DB
state scoped by *date* (today's postings, today's scores, today's queue), never from
in-memory stats handed down by a particular invocation. So `jobbot digest` run twice in a row
- or run standalone vs. as the last stage of `jobbot run` - regenerates the same file as long
as the DB hasn't changed in between. `run_id` is the one field that isn't idempotent (a fresh
id every write); it's a label for "which write produced this", not part of the content.

Table renderer (S5): one row per posting,
no `> reasons` blockquote line between rows - that line was what broke the markdown table in
Obsidian, since a table can't have a non-`|` line in the middle of it."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from jobbot.filter import parse_posted_at

OPEN_STATUSES = ("filtered", "queued", "below_threshold", "score_failed")

MAX_WHY = 140
MAX_GAPS = 80


@dataclass
class DigestCounts:
    discovered: int
    filtered: int
    scored: int
    queued: int
    new_today: int


def compute_counts(conn: sqlite3.Connection, today: str) -> DigestCounts:
    def one(sql: str, *params: object) -> int:
        return conn.execute(sql, params).fetchone()[0]

    return DigestCounts(
        discovered=one("SELECT COUNT(*) FROM postings WHERE date(discovered_at) = ?", today),
        filtered=one(
            "SELECT COUNT(*) FROM postings WHERE date(discovered_at) = ?"
            " AND status NOT IN ('new','rejected_filter')",
            today,
        ),
        scored=one("SELECT COUNT(*) FROM scores WHERE date(scored_at) = ?", today),
        queued=one("SELECT COUNT(*) FROM postings WHERE status = 'queued'"),
        new_today=one(
            "SELECT COUNT(*) FROM postings WHERE status = 'queued' AND date(first_seen) = ?", today
        ),
    )


# Each posting's *latest* score (by rowid - scores are keyed by (posting_id, model,
# prompt_version), so a re-score under a new prompt version adds a row rather than replacing
# one). Composite PRIMARY KEY tables still get an implicit rowid in SQLite unless declared
# WITHOUT ROWID, which this one isn't (jobbot/migrations/001_init.sql).
_SCORED_QUEUE_SQL = """
    SELECT p.*, s.fit, s.reasons, s.gaps
    FROM postings p
    JOIN scores s ON s.posting_id = p.id
        AND s.rowid = (SELECT MAX(rowid) FROM scores s2 WHERE s2.posting_id = p.id)
    WHERE {where}
    ORDER BY s.fit DESC
"""

NEW_TODAY_SQL = _SCORED_QUEUE_SQL.format(where="p.status = 'queued' AND date(p.first_seen) = ?")
STILL_OPEN_SQL = _SCORED_QUEUE_SQL.format(
    where="p.status = 'queued' AND date(p.first_seen) < ? AND p.seen = 0 AND p.not_interested = 0"
)
BY_STATUS_SQL = _SCORED_QUEUE_SQL.format(where="p.status = ?")
DROPPED_REASONS_SQL = (
    "SELECT COALESCE(reason, '(no reason recorded)') r, COUNT(*) c FROM postings"
    " WHERE status = 'rejected_filter' GROUP BY r ORDER BY c DESC"
)


def salary_label(lo: int | None, hi: int | None) -> str:
    if lo is None and hi is None:
        return "salary unknown"
    lo_s, hi_s = (f"${lo:,}" if lo is not None else "?"), (f"${hi:,}" if hi is not None else "?")
    return lo_s if lo == hi else f"{lo_s}-{hi_s}"


def location_label(location: str | None, remote: int | None, near_home: int) -> str:
    kind = "remote" if remote else ("onsite/hybrid" if remote is not None else "location unknown")
    label = f"{kind} ({location})" if location else kind
    return f"{label} ⭐" if near_home else label


def top_n(json_list: str | None, n: int = 2) -> list[str]:
    if not json_list:
        return []
    return json.loads(json_list)[:n]


# --- table renderer -------------------------


def _esc(s: str | None) -> str:
    """Markdown-table-safe: no pipes, no newlines."""
    return re.sub(r"\s+", " ", (s or "")).replace("|", "\\|").strip()


def _clean_reason(s: str) -> str:
    s = _esc(s)
    return re.sub(r"[.;\s]+$", "", s)  # defensive: score.py already strips this at the source


def _join(items: list[str], limit: int) -> str:
    out: list[str] = []
    used = 0
    for it in items:
        it = _clean_reason(it)
        if not it:
            continue
        if used + len(it) + 3 > limit and out:
            break
        out.append(it)
        used += len(it) + 3
    return " · ".join(out) if out else "—"


def _money(n: int | None) -> str:
    return f"${n / 1000:.0f}k" if n else ""


def _salary(row: dict) -> str:
    """Listed salary and/or the S7 estimate, joined by " · ". A levels.fyi estimate is a
    markdown link to its page (`salary_est_url`); the H-1B fallback has none."""
    lo, hi = row.get("salary_min"), row.get("salary_max")
    listed = ""
    if lo or hi:
        listed = f"{_money(lo)}–{_money(hi)}".strip("–") if (lo and hi) else (_money(lo) or _money(hi))
    est = ""
    if row.get("salary_est"):
        elo, ehi, kind, src = row["salary_est"]
        tc = " TC" if kind == "total" else ""  # total comp, not base - levels.fyi pages that don't split
        est = f"~{_money(elo)}–{_money(ehi)}{tc} ({src})"
        if row.get("salary_est_url"):
            est = f"[{est}]({row['salary_est_url']})"
    return " · ".join(x for x in (listed, est) if x) or "unknown"


def _remote_label(location: str | None, remote: int | None) -> str:
    """remote/hybrid/onsite/unknown. ponytail: no dedicated hybrid classifier exists (Tier 0
    only tracks a remote bool) - a literal "hybrid" mention in the location string is the
    cheap signal available; upgrade if postings start misclassifying often."""
    if remote is None:
        return "unknown"
    if remote:
        return "remote"
    if location and "hybrid" in location.lower():
        return "hybrid"
    return "onsite"


def _where(row: dict) -> str:
    mode = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}.get(row.get("remote"), "?")
    loc = _esc(row.get("location") or "")
    star = " ⭐" if row.get("near_home") else ""
    return f"{mode}{(' · ' + loc) if loc and mode != 'Remote' else ''}{star}"


def _age(posted_at: datetime | None, now: datetime | None = None) -> str:
    if not posted_at:
        return "?"
    now = now or datetime.now(UTC)
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=UTC)
    d = (now - posted_at).days
    return "today" if d <= 0 else f"{d}d"


TABLE_HEADER = (
    "| # | Fit | Company | Title | Where | Salary | Age | Why | Gaps | Link | Src |\n"
    "|---:|---:|---|---|---|---|---:|---|---|---|---|"
)


def render_row(n: int, row: dict, now: datetime | None = None) -> str:
    return (
        "| {n} | {fit} | {company} | {title} | {where} | {salary} | {age} | {why} | {gaps} |"
        " [open]({url}) | {src} |"
    ).format(
        n=n,
        fit=int(row.get("fit") or 0),
        company=_esc(row.get("company")),
        title=_esc(row.get("title")),
        where=_where(row),
        salary=_esc(_salary(row)),
        age=_age(row.get("posted_at"), now),
        why=_join(row.get("reasons") or [], MAX_WHY),
        gaps=_join(row.get("gaps") or [], MAX_GAPS),
        url=row.get("url") or "",
        src=_esc(row.get("source")),
    )


def render_table(rows: list[dict], now: datetime | None = None) -> str:
    rows = sorted(
        rows,
        key=lambda r: (
            -int(r.get("fit") or 0),
            -(r.get("posted_at") or datetime.min.replace(tzinfo=UTC)).timestamp(),
        ),
    )
    if not rows:
        return "_nothing new_"
    return TABLE_HEADER + "\n" + "\n".join(render_row(n, r, now) for n, r in enumerate(rows, 1))


def _posting_row_to_dict(
    r: sqlite3.Row, conn: sqlite3.Connection, dashboard_url: str, profile_name: str, salary_floor: int
) -> dict:
    """Row -> renderer dict. The Link cell points at the dashboard card (S6: phone -> dashboard
    -> posting; the external URL lives inside the card). Salary estimates (S7) are read from
    the salary_estimates cache for every posting; the "below floor" marker only fires when the
    posting lists nothing itself (the listed salary decides when there is one)."""
    from jobbot.salary import estimate_for

    posted = parse_posted_at(r["posted_at"])
    reasons = json.loads(r["reasons"] or "[]")
    salary_est = salary_est_url = None
    est = estimate_for(conn, r["id"])
    if est is not None:
        salary_est, salary_est_url = (est.low, est.high, est.kind, est.source), est.url
        if r["salary_min"] is None and r["salary_max"] is None and est.high < salary_floor:
            reasons = ["⚠️ est. below floor", *reasons]
    return dict(
        id=r["id"],
        fit=r["fit"],
        company=r["company"],
        title=r["title"],
        remote=_remote_label(r["location"], r["remote"]),
        location=r["location"],
        near_home=bool(r["near_home"]),
        salary_min=r["salary_min"],
        salary_max=r["salary_max"],
        salary_est=salary_est,
        salary_est_url=salary_est_url,
        posted_at=datetime(posted.year, posted.month, posted.day, tzinfo=UTC) if posted else None,
        reasons=reasons,
        gaps=json.loads(r["gaps"] or "[]"),
        url=f"{dashboard_url}/p/{profile_name}/job/{r['id']}",
        source=r["source"],
    )


# --- digest assembly -----------------------------------------------------------------------


def render_digest(
    conn: sqlite3.Connection,
    vault_path: Path,
    score_threshold: int,
    profile_name: str,
    digest_dir: str = "Jobs/{profile}",
    run_id: str | None = None,
    dashboard_url: str = "http://127.0.0.1:8787",
    salary_floor: int = 0,
) -> Path:
    run_id = run_id or uuid.uuid4().hex[:10]

    def rows_of(rows: list[sqlite3.Row]) -> list[dict]:
        return [_posting_row_to_dict(r, conn, dashboard_url, profile_name, salary_floor) for r in rows]

    today = date.today().isoformat()
    counts = compute_counts(conn, today)

    new_rows = conn.execute(NEW_TODAY_SQL, (today,)).fetchall()
    open_rows = conn.execute(STILL_OPEN_SQL, (today,)).fetchall()
    dropped = conn.execute(DROPPED_REASONS_SQL).fetchall()
    below_threshold_n = conn.execute(
        "SELECT COUNT(*) FROM postings WHERE status = 'below_threshold'"
    ).fetchone()[0]
    score_failed_n = conn.execute("SELECT COUNT(*) FROM postings WHERE status = 'score_failed'").fetchone()[0]
    skipped_n = conn.execute("SELECT COUNT(*) FROM postings WHERE status = 'skipped'").fetchone()[0]
    closed_n = conn.execute("SELECT COUNT(*) FROM postings WHERE status = 'closed'").fetchone()[0]
    total_rejected = sum(r["c"] for r in dropped)

    lines = [
        "---",
        f"date: {today}",
        f"run_id: {run_id}",
        f"discovered: {counts.discovered}",
        f"filtered: {counts.filtered}",
        f"scored: {counts.scored}",
        f"queued: {counts.queued}",
        f"new_today: {counts.new_today}",
        "---",
        "",
        f"# Job digest — {today}",
        "",
        f"## New today (fit ≥ {score_threshold})",
        "",
        render_table(rows_of(new_rows)),
        "",
        "## Still open from earlier runs",
        "",
        render_table(rows_of(open_rows)),
        "",
        "## Dropped",
        "",
        "<details>",
        f"<summary>{total_rejected} rejected by filter, {below_threshold_n} scored below"
        f" threshold, {score_failed_n} score_failed, {skipped_n} duplicate, {closed_n} closed</summary>",
        "",
        "| Reason | Count |",
        "|---|---|",
        *([f"| {r['r']} | {r['c']} |" for r in dropped] or ["| _none_ | 0 |"]),
        "",
        "</details>",
        "",
    ]

    out_dir = vault_path / digest_dir.format(profile=profile_name)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{today}.md"
    content = "\n".join(lines)
    path.write_text(content)
    (out_dir / "_latest.md").write_text(content)

    # "All jobs.md": every scored posting, incl. seen/not_interested (not filter-rejected/closed/dupes).
    queued = conn.execute(BY_STATUS_SQL, ("queued",)).fetchall()
    below = conn.execute(BY_STATUS_SQL, ("below_threshold",)).fetchall()

    def posting_rows_of(rows: list[sqlite3.Row]) -> list[dict]:
        # Link straight to the posting (works with the dashboard down), not the dashboard card.
        return [{**d, "url": r["apply_url"] or r["url"]} for d, r in zip(rows_of(rows), rows, strict=True)]

    (out_dir / "All jobs.md").write_text(
        "\n".join(
            [
                "---",
                f"date: {today}",
                f"queued: {len(queued)}",
                f"below_threshold: {len(below)}",
                "---",
                "",
                f"# All jobs — {profile_name}",
                "",
                f"## Queued (fit ≥ {score_threshold}) — {len(queued)}",
                "",
                render_table(posting_rows_of(queued)),
                "",
                f"## Below threshold — {len(below)}",
                "",
                render_table(posting_rows_of(below)),
                "",
            ]
        )
    )
    return path


def _demo() -> None:
    """ponytail self-check: the vault digest_table.py __main__ self-test, run as a unit
    check here since digest.py is where that renderer now lives."""
    demo = [
        dict(
            fit=92,
            company="Plaid",
            title="Senior Software Engineer, Full Stack",
            remote="remote",
            location="San Francisco HQ",
            near_home=False,
            salary_min=None,
            salary_max=None,
            salary_est=(185000, 240000, "total", "levels.fyi"),
            posted_at=datetime(2026, 9, 1, tzinfo=UTC),
            reasons=[
                "6 years full-stack matches the core requirement.;",
                "Python/FastAPI + Angular/Vue align with must-haves.",
            ],
            gaps=["No GraphQL"],
            url="https://jobs.ashbyhq.com/plaid/x",
            source="ashby",
        ),
        dict(
            fit=88,
            company="Samsara",
            title="Data Engineer | Platform",
            remote="hybrid",
            location="Charlotte, NC",
            near_home=True,
            salary_min=140000,
            salary_max=175000,
            posted_at=datetime(2026, 9, 13, tzinfo=UTC),
            reasons=["2 years PySpark matches."],
            gaps=[],
            url="https://samsara.com/x",
            source="greenhouse",
        ),
    ]
    out = render_table(demo, now=datetime(2026, 9, 14, tzinfo=UTC))
    assert out.startswith(TABLE_HEADER), "table must start with the fixed header row"
    assert "\n> " not in out, "no blockquote line may appear between table rows"
    assert len(out.splitlines()) == 4, "header + separator + two data rows, no extra lines"
    assert "6 years full-stack matches the core requirement · Python/FastAPI" in out, (
        "trailing '.;' artefact must be stripped from a reason"
    )
    assert "13d" in out and "1d" in out, "age must render as Nd"
    assert "~$185k–$240k TC (levels.fyi)" in out, "estimate renders with source and TC suffix"
    assert _age(datetime(2026, 9, 14, tzinfo=UTC), now=datetime(2026, 9, 14, tzinfo=UTC)) == "today"
    assert out.splitlines()[2].startswith("| 1 |"), "rows must be numbered from 1"
    assert out.splitlines()[3].startswith("| 2 |"), "row numbers must increment per row"
    assert render_table([]) == "_nothing new_"
    print("digest table renderer self-check OK")


if __name__ == "__main__":
    _demo()
