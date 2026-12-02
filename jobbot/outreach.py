"""Recruiter email drafts (Tier 0, no model, off by default: settings.recruiter_drafts).

Writes an RFC 822 .eml file with the resume attached and `X-Unsent: 1`, so Apple Mail /
Outlook / Thunderbird open it as an editable draft. There is deliberately no SMTP or mail API
code in jobbot: a draft is never sent by the bot, only by you from your mail app.

The text comes from profiles/<name>/recruiter_email.md if present, else
config/defaults/recruiter_email.md: a `Subject:` line, a blank line, then the body, with
{title} {company} {job_id} {url} {recruiter} {name} {phone} placeholders."""

from __future__ import annotations

import re
import sqlite3
from email.message import EmailMessage
from pathlib import Path

from jobbot import records
from jobbot.apply.forms import parse_profile
from jobbot.config import REPO, Profile

DEFAULT_TEMPLATE = REPO / "config" / "defaults" / "recruiter_email.md"


class DraftsDisabled(RuntimeError):
    pass


def _fill(text: str, values: dict[str, str]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), text)


def build(
    conn: sqlite3.Connection, prof: Profile, posting_id: int, to: str, recruiter: str = ""
) -> EmailMessage:
    p = conn.execute(
        "SELECT title, company, external_id, url, apply_url FROM postings WHERE id = ?", (posting_id,)
    ).fetchone()
    if p is None:
        raise KeyError(f"no posting {posting_id}")
    me = parse_profile((prof.dir / "profile.md").read_text()) if (prof.dir / "profile.md").exists() else {}
    values = {
        "title": p["title"] or "", "company": p["company"] or "", "job_id": p["external_id"] or "",
        "url": p["url"] or p["apply_url"] or "", "recruiter": recruiter.split(" ")[0] or "there",
        "name": me.get("preferred name") or me.get("full name", ""), "phone": me.get("phone", ""),
    }  # fmt: skip
    own = prof.dir / "recruiter_email.md"
    head, _, body = _fill((own if own.exists() else DEFAULT_TEMPLATE).read_text(), values).partition("\n\n")
    msg = EmailMessage()
    msg["To"] = to
    if me.get("email"):
        msg["From"] = me["email"]
    msg["Subject"] = head.removeprefix("Subject:").strip()
    msg["X-Unsent"] = "1"  # open as a draft, not a received message
    msg.set_content(body.strip() + "\n")
    # attach exactly what was sent with the application, else the profile's current resume
    rec = records.get(conn, posting_id)
    resume = Path(rec["resume_file"]) if rec and rec["resume_file"] else prof.dir / "resume.pdf"
    if resume.exists():
        name = re.sub(r"^[0-9a-f]{12}-", "", resume.name)  # drop the content-address prefix
        msg.add_attachment(resume.read_bytes(), maintype="application", subtype="pdf", filename=name)
    return msg


def write_draft(
    conn: sqlite3.Connection, prof: Profile, posting_id: int, to: str, recruiter: str = "", *, enabled: bool
) -> Path:
    """Save the draft under <data>/drafts/ and return its path. Never sends."""
    if not enabled:
        raise DraftsDisabled("recruiter drafts are off: set recruiter_drafts: true in settings")
    msg = build(conn, prof, posting_id, to, recruiter)
    slug = re.sub(r"[^a-z0-9]+", "-", to.lower()).strip("-")
    out = prof.data_dir / "drafts" / f"{posting_id}-{slug}.eml"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(bytes(msg))
    return out
