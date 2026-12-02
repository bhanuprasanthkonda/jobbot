from __future__ import annotations

import email
import email.policy
from pathlib import Path

import pytest

from jobbot import outreach, records
from jobbot.config import Profile


@pytest.fixture
def prof(tmp_path: Path) -> Profile:
    d = tmp_path / "profiles" / "alice"
    d.mkdir(parents=True)
    (d / "profile.md").write_text(
        "- Full name: Alice Example\n- Email: alice@example.com\n- Phone: 555-0100\n"
    )
    (d / "resume.pdf").write_bytes(b"%PDF current")
    return Profile(name="alice", dir=d)


def _posting(conn):
    conn.execute(
        "INSERT INTO postings (id, source, external_id, dedupe_hash, status, company, title, url)"
        " VALUES (1, 'lever', 'J-42', 'h', 'queued', 'Acme', 'Backend Engineer', 'https://jobs.example.com/42')"
    )


def test_off_by_default_writes_nothing(conn, prof):
    _posting(conn)
    with pytest.raises(outreach.DraftsDisabled):
        outreach.write_draft(conn, prof, 1, "sam@acme.example", enabled=False)
    assert not (prof.data_dir / "drafts").exists()


def test_draft_is_an_unsent_eml_with_the_recorded_resume(conn, prof, tmp_path):
    _posting(conn)
    sent = tmp_path / "tailored.pdf"
    sent.write_bytes(b"%PDF tailored")
    records.record(conn, prof.data_dir, 1, resume=sent)
    path = outreach.write_draft(conn, prof, 1, "sam@acme.example", "Sam Lee", enabled=True)
    msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    assert msg["X-Unsent"] == "1" and msg["To"] == "sam@acme.example" and msg["From"] == "alice@example.com"
    assert msg["Subject"] == "Backend Engineer at Acme (J-42)"
    body = msg.get_body(("plain",)).get_content()
    assert "Hi Sam," in body and "https://jobs.example.com/42" in body and "Alice Example" in body
    (att,) = list(msg.iter_attachments())
    assert att.get_filename() == "tailored.pdf" and att.get_content() == b"%PDF tailored"


def test_no_mail_sending_code_anywhere():
    import jobbot

    src = "\n".join(p.read_text() for p in Path(jobbot.__file__).parent.rglob("*.py"))
    assert "smtplib" not in src and "send_message(" not in src
