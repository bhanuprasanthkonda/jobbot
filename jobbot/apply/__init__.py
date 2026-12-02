"""P3a apply-with-bot. A generic engine (driver + forms) with thin quirk modules for
Greenhouse / Lever / Ashby (where the form lives, resume upload, Submit button, option lists)
and an experimental `generic` target for any other non-Workday site. This module owns the
`applications` state machine and the submit gate (CLAUDE.md hard rule 1):

    approved -> filling -> awaiting_final_confirm -> confirmed -> submitting -> submitted
                  |               |                                   '-> failed
                  '-> needs_human '-> cancelled / failed (tab closed before submit)
                        |               |
                        '---------------'-> submitted (the human submitted in the bot's tab)

The only way into `approved` is `approve()`, called by the dashboard's "Apply with bot" POST.
The only way into `confirmed` is `confirm()`, the dashboard's "Confirm submit" POST (or
`jobbot apply <id> --confirm`). `assert_may_submit()` is checked right before the Submit
click and reads nothing but the DB row - no flag, env var or argument can widen it.
Every transition is a conditional UPDATE (WHERE status = <expected>), so a cancel that lands
mid-fill wins over the worker."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import ModuleType
from urllib.parse import urlparse

from jobbot.apply import ashby, generic, greenhouse, lever

HANDLERS: dict[str, ModuleType] = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby}
# Never a target: LinkedIn/Indeed are discovery only (hard rule 3); Workday needs an account.
BLOCKED_HOSTS = ("linkedin.com", "indeed.com", "myworkdayjobs.com", "workday.com", "myworkdaysite.com")

ACTIVE = ("approved", "filling", "awaiting_final_confirm", "confirmed", "submitting")
RETRYABLE = ("failed", "needs_human", "cancelled")


class NotApproved(PermissionError):
    """Raised by the submit gate. Never caught to retry - the posting just isn't submitted."""


class Stop(Exception):  # noqa: N818 - a control-flow signal, not an error type
    """Stop filling this posting: status (needs_human | failed) + a human-readable reason, and
    optionally [(field, why)] to point the human at in the open tab (the overlay)."""

    def __init__(self, status: str, reason: str, items: list | None = None):
        super().__init__(reason)
        self.status, self.reason, self.items = status, reason, items or []


def target(conn: sqlite3.Connection, posting: sqlite3.Row | dict) -> tuple[str, ModuleType] | None:
    """(form URL, quirk module) for a posting, or None when the bot can't go there. Greenhouse
    / Lever / Ashby postings found on their own board API go straight to the ATS-hosted form;
    anything else with an http apply URL that isn't Workday/LinkedIn/Indeed gets the
    experimental generic engine."""
    ats = posting["ats_type"]
    if ats in HANDLERS and posting["source"] == ats:
        row = conn.execute(
            "SELECT ats_slug FROM companies WHERE name = ? AND ats_type = ?", (posting["company"], ats)
        ).fetchone()
        if row and row[0]:
            return HANDLERS[ats].FORM_URL.format(slug=row[0], id=posting["external_id"]), HANDLERS[ats]
    url = posting["apply_url"] or posting["url"] or ""
    host = (urlparse(url).hostname or "").lower()
    if ats == "workday" or not url.startswith(("http://", "https://")) or not host:
        return None
    if any(host == h or host.endswith("." + h) for h in BLOCKED_HOSTS):
        return None
    return url, generic


def form_url(conn: sqlite3.Connection, posting: sqlite3.Row | dict) -> str | None:
    t = target(conn, posting)
    return t[0] if t else None


def experimental(conn: sqlite3.Connection, posting: sqlite3.Row | dict) -> bool:
    t = target(conn, posting)
    return t is not None and t[1] is generic


def get(conn: sqlite3.Connection, posting_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM applications WHERE posting_id = ?", (posting_id,)).fetchone()


def approve(conn: sqlite3.Connection, posting_id: int, email: str) -> bool:
    """The human's "Apply with bot" click. New row, or a retry of a failed / needs_human /
    cancelled one. False if it's already in flight or submitted."""
    cur = conn.execute(
        "INSERT INTO applications (posting_id, status, email, updated_at)"
        " VALUES (?, 'approved', ?, datetime('now'))"
        " ON CONFLICT(posting_id) DO UPDATE SET status = 'approved', email = excluded.email,"
        " error = NULL, answers = NULL, updated_at = datetime('now')"
        f" WHERE applications.status IN ({', '.join('?' * len(RETRYABLE))})",
        (posting_id, email, *RETRYABLE),
    )
    return cur.rowcount == 1


def transition(
    conn: sqlite3.Connection, posting_id: int, frm: tuple[str, ...], to: str, error: str | None = None
) -> bool:
    cur = conn.execute(
        f"UPDATE applications SET status = ?, error = ?, updated_at = datetime('now')"
        f" WHERE posting_id = ? AND status IN ({', '.join('?' * len(frm))})",
        (to, error, posting_id, *frm),
    )
    return cur.rowcount == 1


def claim_next(conn: sqlite3.Connection) -> int | None:
    """Oldest approved posting -> filling. One worker per profile (flock), so no race here."""
    row = conn.execute(
        "SELECT posting_id FROM applications WHERE status = 'approved'"
        " ORDER BY updated_at, posting_id LIMIT 1"
    ).fetchone()
    if row is None or not transition(conn, row[0], ("approved",), "filling"):
        return None
    return row[0]


def confirm(conn: sqlite3.Connection, posting_id: int) -> bool:
    return transition(conn, posting_id, ("awaiting_final_confirm",), "confirmed")


def cancel(conn: sqlite3.Connection, posting_id: int) -> bool:
    return transition(conn, posting_id, ("approved", "filling", "awaiting_final_confirm"), "cancelled")


def assert_may_submit(conn: sqlite3.Connection, posting_id: int, confirm_before_submit: bool) -> None:
    """Hard rule 1. The Submit click happens only if the row says a human approved it:
    `confirmed` (the human clicked Confirm submit after seeing the filled form), or - only when
    settings.confirm_before_submit is off AND the bot drafted no free-text answer AND left no
    consent question for the human AND it's not an experimental (generic-site) application -
    `filling`, which is reachable solely from the human's `approved`. Anything else (no row,
    dry-run, cancelled, needs_human, ...) raises."""
    row = get(conn, posting_id)
    status = row["status"] if row else None
    posting = conn.execute("SELECT * FROM postings WHERE id = ?", (posting_id,)).fetchone()
    native = posting is not None and target(conn, posting) is not None and not experimental(conn, posting)
    rec = answers(row)
    review = confirm_before_submit or bool(rec.get("drafts")) or bool(rec.get("human")) or not native
    allowed = {"confirmed"} if review else {"confirmed", "filling"}
    if status not in allowed:
        raise NotApproved(f"posting {posting_id}: application status is {status!r}, not approved")
    if not transition(conn, posting_id, (status,), "submitting"):
        raise NotApproved(f"posting {posting_id}: status changed under us")


def answers(row: sqlite3.Row | None) -> dict:
    """applications.answers: {"drafts": [...], "fields": [...], "human": [...], "help": [...]} -
    the bot's drafted free-text answers, every form field as last read back (label, value now,
    source, required, flag), the consent questions left for the human, and what the overlay in
    the bot's tab points at ({label, why, draft}) for the dashboard pop-up. (Pre-2026-10-06
    rows hold just the drafts list.)"""
    data = json.loads(row["answers"]) if row is not None and row["answers"] else {}
    return {"drafts": data} if isinstance(data, list) else data


def drafts(row: sqlite3.Row | None) -> list[dict]:
    """The bot-drafted free-text answers on an application: [{key, sel, question, draft,
    final, written}] - `final` is what the human approved/edited, `written` what's in the form."""
    return answers(row).get("drafts", [])


def save_answers(conn: sqlite3.Connection, posting_id: int, **parts: list) -> None:
    """Replace the given parts (drafts= / fields= / human= / help=) of applications.answers."""
    data = answers(get(conn, posting_id)) | parts
    conn.execute(
        "UPDATE applications SET answers = ?, updated_at = datetime('now') WHERE posting_id = ?",
        (json.dumps(data, ensure_ascii=False), posting_id),
    )


def save_drafts(conn: sqlite3.Connection, posting_id: int, items: list[dict]) -> None:
    save_answers(conn, posting_id, drafts=items)


def edit_drafts(conn: sqlite3.Connection, posting_id: int, finals: dict[int, str]) -> bool:
    """The human's "Save edits": new final text per draft index, only while awaiting confirm.
    The worker writes them into the still-open form before it may submit."""
    conn.execute("BEGIN IMMEDIATE")  # the worker marks `written` on the same JSON
    try:
        row = get(conn, posting_id)
        if row is None or row["status"] != "awaiting_final_confirm":
            return False
        items = drafts(row)
        for i, text in finals.items():
            if 0 <= i < len(items):
                items[i]["final"] = text.strip()
        save_drafts(conn, posting_id, items)
        return True
    finally:
        conn.execute("COMMIT")


def receipts_dir(data_dir: Path, posting_id: int) -> Path:
    d = data_dir / "receipts" / str(posting_id)
    d.mkdir(parents=True, exist_ok=True)
    return d
