"""Strict application records (Tier 0, no model): for every applied posting, keep the JD text,
the posting URL, the exact resume file + a version label, the cover letter (if any) and when.

Resumes are copied into <data>/resumes/<sha256[:12]>-<name>, so two different files can never
share a path and a record's resume is never overwritten by a later edit of the profile's
resume.pdf. Automatic paths (bot submit, human submit in the bot window, "Mark applied") keep
the first record; `jobbot record` replaces one on purpose."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from pathlib import Path


def store_resume(data_dir: Path, resume: Path) -> tuple[Path, str]:
    """Copy `resume` into data/resumes/ under a content-addressed name. (path, sha256)."""
    sha = hashlib.sha256(resume.read_bytes()).hexdigest()
    dest = data_dir / "resumes" / f"{sha[:12]}-{resume.name}"
    if not dest.exists():  # same name = same bytes: nothing to do, nothing overwritten
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(resume, dest)
    return dest, sha


def record(
    conn: sqlite3.Connection,
    data_dir: Path,
    posting_id: int,
    *,
    resume: Path | None = None,
    version: str | None = None,
    cover_letter: str | None = None,
    by: str = "jobbot",
    replace: bool = False,
) -> bool:
    """Write the record. False if the posting doesn't exist, or a record exists and not replace."""
    p = conn.execute(
        "SELECT url, apply_url, description, requirements FROM postings WHERE id = ?", (posting_id,)
    ).fetchone()
    if p is None:
        return False
    resume_file = sha = None
    if resume is not None and resume.exists():
        dest, sha = store_resume(data_dir, resume)
        resume_file = str(dest)
        version = version or f"{resume.stem}@{sha[:12]}"
    jd = "\n\n".join(x for x in (p["description"], p["requirements"]) if x) or None
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    cur = conn.execute(
        f"{verb} INTO application_records (posting_id, posting_url, jd_text, resume_file,"
        " resume_version, resume_sha256, cover_letter, recorded_by) VALUES (?,?,?,?,?,?,?,?)",
        (posting_id, p["apply_url"] or p["url"], jd, resume_file, version, sha, cover_letter or None, by),
    )
    return cur.rowcount == 1


def get(conn: sqlite3.Connection, posting_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM application_records WHERE posting_id = ?", (posting_id,)).fetchone()
