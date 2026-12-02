"""SQLite access. Plain sqlite3 + numbered SQL migrations in jobbot/migrations/.

Why not sqlmodel: six tables, pydantic already types the stage boundaries, and the
rules want explicit numbered migrations anyway. An ORM would add SQLAlchemy and a second
model layer for nothing.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def connect(db_path: Path) -> sqlite3.Connection:
    """Open (creating parent dirs) with sane pragmas. Does not migrate."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None)  # autocommit; explicit BEGIN when needed
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def applied_migrations(conn: sqlite3.Connection) -> set[int]:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)")
    return {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}


def pending_migrations(conn: sqlite3.Connection) -> list[Path]:
    done = applied_migrations(conn)
    files = sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))
    return [f for f in files if int(f.name[:3]) not in done]


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Apply pending migrations in order, each in its own transaction. Returns names applied."""
    applied: list[str] = []
    for f in pending_migrations(conn):
        version = int(f.name[:3])
        # foreign_keys can only be toggled outside a transaction; off for the duration of the
        # script so a migration can rebuild a table (SQLite has no ALTER ... CHECK) without
        # tripping FK enforcement on the tables that reference it, back on right after.
        conn.execute("PRAGMA foreign_keys=OFF")
        # executescript commits any open transaction first, so the BEGIN/COMMIT live inside the script
        conn.executescript(
            f"BEGIN;\n{f.read_text()}\nINSERT INTO schema_migrations (version) VALUES ({version});\nCOMMIT;"
        )
        conn.execute("PRAGMA foreign_keys=ON")
        applied.append(f.name)
    return applied


POSTING_FIELDS = [
    "url", "company", "title", "location", "salary_min", "salary_max", "salary_currency",
    "description", "requirements", "ats_type", "apply_url", "posted_at",
]  # fmt: skip

ATS_TYPES = {"greenhouse", "lever", "ashby", "smartrecruiters", "workday", "workable", "bamboohr"}


def upsert_posting(
    conn: sqlite3.Connection, *, source: str, external_id: str, dedupe_hash: str, fields: dict
) -> tuple[int, bool]:
    """Insert or refresh a posting by (source, external_id). Never touches `status` on an
    existing row — filter/score/apply own that transition, not discovery. Returns (id, is_new)."""
    row = conn.execute(
        "SELECT id FROM postings WHERE source = ? AND external_id = ?", (source, external_id)
    ).fetchone()
    values = [fields.get(f) for f in POSTING_FIELDS]
    if row is None:
        cols = ["source", "external_id", "dedupe_hash", *POSTING_FIELDS]
        conn.execute(
            f"INSERT INTO postings ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [source, external_id, dedupe_hash, *values],
        )
        new_id = conn.execute(
            "SELECT id FROM postings WHERE source = ? AND external_id = ?", (source, external_id)
        ).fetchone()[0]
        return new_id, True
    set_clause = ", ".join(f"{f} = ?" for f in POSTING_FIELDS)
    conn.execute(
        f"UPDATE postings SET {set_clause}, dedupe_hash = ?, last_seen = datetime('now'), missed_runs = 0"
        " WHERE id = ?",
        [*values, dedupe_hash, row[0]],
    )
    return row[0], False


def skip_as_duplicate(conn: sqlite3.Connection, posting_id: int, of_source: str, of_external_id: str) -> None:
    conn.execute(
        "UPDATE postings SET status = 'skipped', reason = ? WHERE id = ?",
        (f"duplicate_of:{of_source}:{of_external_id}", posting_id),
    )


def resolve_cross_source_dupe(
    conn: sqlite3.Connection,
    *,
    posting_id: int,
    dedupe_hash: str,
    source: str,
    external_id: str,
    ats_type: str | None,
) -> bool:
    """Cross-source dedupe by fuzzy (company, title, city) hash. Keeps whichever record's
    apply_url is on a real ATS; between two of the same kind, keeps the one already in the
    DB. Returns True if the just-inserted `posting_id` lost and was itself marked skipped.

    ponytail: resolved once at insert time only — a competing source arriving in a later run
    after this one already advanced won't retroactively demote it.
    """
    is_ats = ats_type in ATS_TYPES
    others = conn.execute(
        "SELECT id, source, external_id, ats_type FROM postings"
        " WHERE dedupe_hash = ? AND id != ? AND status != 'skipped'",
        (dedupe_hash, posting_id),
    ).fetchall()
    for o in others:
        other_is_ats = o["ats_type"] in ATS_TYPES
        if is_ats and not other_is_ats:
            skip_as_duplicate(conn, o["id"], source, external_id)
        else:
            # other wins: either it's the ATS record and we're not, or neither is an ATS
            # record, in which case the one already in the DB (first-seen) wins
            skip_as_duplicate(conn, posting_id, o["source"], o["external_id"])
            return True
    return False


def upsert_company(
    conn: sqlite3.Connection, *, name: str, domain: str | None, ats_type: str, ats_slug: str | None
) -> None:
    conn.execute(
        "INSERT INTO companies (name, domain, ats_type, ats_slug) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(name) DO UPDATE SET domain = excluded.domain, ats_type = excluded.ats_type,"
        " ats_slug = excluded.ats_slug",
        (name, domain, ats_type, ats_slug),
    )


def log_usage(
    conn: sqlite3.Connection,
    *,
    model: str,
    task: str,
    tokens_in: int,
    tokens_out: int,
    est_cost: float,
) -> None:
    conn.execute(
        "INSERT INTO model_usage (date, model, task, tokens_in, tokens_out, est_cost)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (date.today().isoformat(), model, task, tokens_in, tokens_out, est_cost),
    )


def spend_today(conn: sqlite3.Connection) -> float:
    row = conn.execute(
        "SELECT COALESCE(SUM(est_cost), 0) FROM model_usage WHERE date = ?",
        (date.today().isoformat(),),
    ).fetchone()
    return float(row[0])
