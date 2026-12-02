"""Review actions: the by-hand triage that sits on top of the read-only `postings`/`scores`
data - star, dismiss (with a reason chip), mark applied, move an application through its
funnel, leave a note. Every action is one append-only row in `reviews` (jobbot/migrations/
010_reviews.sql), same idiom as `scores`: state is "whatever the latest row says", nothing is
ever updated in place, so undo is just deleting the most recent row.

Reviews tables are a personal triage log (hundreds, not millions, of rows), so `load_states`
folds the whole log in Python rather than writing a five-way conditional-aggregation SQL query
to reconstruct "current star/dismiss/applied/status per posting" - boring beats clever here.

Also updates the legacy `postings.seen` / `postings.not_interested` columns (S3/S4) as a side
effect of dismiss/star/applied, because `jobbot/digest.py`'s STILL_OPEN_SQL already filters on
them (`p.seen = 0 AND p.not_interested = 0`) and S6 must not edit digest.py. Without this, a
posting triaged in the dashboard would keep reappearing in the "Still open" digest section
forever.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

DISMISS_REASONS = ["too_senior", "too_junior", "location", "salary", "company", "other"]
APPLICATION_STATUSES = ["applied", "phone_screen", "interview", "offer", "rejected", "withdrawn"]
_ACTIONS = {"star", "unstar", "dismiss", "applied", "status", "note"}


@dataclass
class PostingState:
    starred: bool = False
    dismissed: bool = False
    dismiss_reason: str | None = None
    applied: bool = False
    applied_at: str | None = None
    applied_notes: str | None = None
    status: str | None = None
    notes: list[dict] = field(default_factory=list)  # [{"note": ..., "at": ...}], newest last


def _fold(rows: list[sqlite3.Row]) -> PostingState:
    s = PostingState()
    for r in rows:
        action = r["action"]
        if action == "star":
            s.starred = True
        elif action == "unstar":
            s.starred = False
        elif action == "dismiss":
            s.dismissed = True
            s.dismiss_reason = r["value"]
        elif action == "applied":
            s.applied = True
            s.dismissed = False
            s.applied_at = r["value"]
            s.applied_notes = r["note"]
            s.status = s.status or "applied"
        elif action == "status":
            s.status = r["value"]
        elif action == "note":
            s.notes.append({"note": r["note"], "at": r["at"]})
    return s


def state_for(conn: sqlite3.Connection, posting_id: int) -> PostingState:
    rows = conn.execute(
        "SELECT * FROM reviews WHERE posting_id = ? ORDER BY id ASC", (posting_id,)
    ).fetchall()
    return _fold(rows)


def load_states(conn: sqlite3.Connection, profile: str) -> dict[int, PostingState]:
    """One state per posting_id that has at least one review row, for this profile."""
    rows = conn.execute(
        "SELECT * FROM reviews WHERE profile = ? ORDER BY posting_id ASC, id ASC", (profile,)
    ).fetchall()
    grouped: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        grouped.setdefault(r["posting_id"], []).append(r)
    return {pid: _fold(rs) for pid, rs in grouped.items()}


def record(
    conn: sqlite3.Connection,
    *,
    posting_id: int,
    profile: str,
    action: str,
    value: str | None = None,
    note: str | None = None,
) -> int:
    if action not in _ACTIONS:
        raise ValueError(f"unknown review action: {action}")
    conn.execute(
        "INSERT INTO reviews (posting_id, profile, action, value, note) VALUES (?, ?, ?, ?, ?)",
        (posting_id, profile, action, value, note),
    )
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def toggle_star(conn: sqlite3.Connection, posting_id: int, profile: str) -> bool:
    starring = not state_for(conn, posting_id).starred
    record(conn, posting_id=posting_id, profile=profile, action="star" if starring else "unstar")
    if starring:
        conn.execute("UPDATE postings SET seen = 1 WHERE id = ?", (posting_id,))
    return starring


def dismiss(conn: sqlite3.Connection, posting_id: int, profile: str, reason: str) -> None:
    if reason not in DISMISS_REASONS:
        raise ValueError(f"unknown dismiss reason: {reason}")
    record(conn, posting_id=posting_id, profile=profile, action="dismiss", value=reason)
    conn.execute("UPDATE postings SET seen = 1, not_interested = 1 WHERE id = ?", (posting_id,))


def mark_applied(
    conn: sqlite3.Connection, posting_id: int, profile: str, applied_date: str, notes: str = ""
) -> None:
    record(conn, posting_id=posting_id, profile=profile, action="applied", value=applied_date, note=notes)
    conn.execute("UPDATE postings SET seen = 1, not_interested = 0 WHERE id = ?", (posting_id,))


def set_status(conn: sqlite3.Connection, posting_id: int, profile: str, status: str) -> None:
    if status not in APPLICATION_STATUSES:
        raise ValueError(f"unknown application status: {status}")
    record(conn, posting_id=posting_id, profile=profile, action="status", value=status)


def add_note(conn: sqlite3.Connection, posting_id: int, profile: str, text: str) -> None:
    record(conn, posting_id=posting_id, profile=profile, action="note", note=text)


def undo_last(conn: sqlite3.Connection, profile: str) -> sqlite3.Row | None:
    """Deletes and returns the most recent review row for this profile, across all postings -
    "undo" means undo the last thing I did, not the last thing done to a particular posting."""
    row = conn.execute(
        "SELECT * FROM reviews WHERE profile = ? ORDER BY id DESC LIMIT 1", (profile,)
    ).fetchone()
    if row is None:
        return None
    conn.execute("DELETE FROM reviews WHERE id = ?", (row["id"],))
    return row


def _demo() -> None:
    """ponytail self-check: fold logic + undo, no DB needed for the fold half."""

    class R(dict):
        def __getitem__(self, k):
            return dict.get(self, k)

    rows = [
        R(action="star", value=None, note=None, at="t1"),
        R(action="dismiss", value="too_senior", note=None, at="t2"),
        R(action="applied", value="2026-09-14", note="referred by X", at="t3"),
        R(action="note", value=None, note="recruiter called", at="t4"),
        R(action="status", value="phone_screen", note=None, at="t5"),
    ]
    s = _fold(rows)  # type: ignore[arg-type]
    assert s.starred is True
    assert s.applied is True and s.dismissed is False, "applying un-dismisses"
    assert s.status == "phone_screen", "a later status row overrides the implicit 'applied' status"
    assert s.applied_notes == "referred by X"
    assert len(s.notes) == 1 and s.notes[0]["note"] == "recruiter called"
    print("reviews fold self-check OK")


if __name__ == "__main__":
    _demo()
