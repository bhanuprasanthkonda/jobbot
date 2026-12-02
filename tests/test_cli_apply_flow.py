"""The commands the /search and /apply Claude Code skills drive: postings list --sort pay,
postings show, record, draft-email."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from jobbot import cli, db, records
from jobbot.config import Profile, Settings


@pytest.fixture
def run(tmp_path: Path, monkeypatch):
    d = tmp_path / "alice"
    d.mkdir()
    (d / "criteria.yaml").write_text("functions: []\ntc_floor: 200000\n")
    (d / "resume.pdf").write_bytes(b"%PDF")
    prof = Profile(name="alice", dir=d)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    for i, (title, hi, fit) in enumerate([("Low pay", 150_000, 90), ("High pay", 250_000, 60)], 1):
        conn.execute(
            "INSERT INTO postings (id, source, external_id, dedupe_hash, status, company, title, url,"
            " salary_max, description) VALUES (?, 'lever', ?, ?, 'queued', 'Acme', ?, ?, ?, 'JD text')",
            (i, str(i), f"h{i}", title, f"https://jobs.example.com/{i}", hi),
        )
        conn.execute(
            "INSERT INTO scores (posting_id, model, prompt_version, fit, reasons, gaps, red_flags)"
            " VALUES (?, 'm', 1, ?, '[]', '[]', '[]')",
            (i, fit),
        )
    settings = Settings(vault_path=tmp_path / "vault", recruiter_drafts=False)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "_profile", lambda ctx: prof)
    runner = CliRunner()
    return (lambda *a: runner.invoke(cli.app, list(a))), conn, prof, settings


def test_list_sorts_by_pay_and_min_pay_uses_tc_floor(run):
    invoke, *_ = run
    out = invoke("postings", "list", "--sort", "pay").output
    assert out.index("High pay") < out.index("Low pay")
    assert "#2 " in out  # the id /apply <id> needs
    out = invoke("postings", "list", "--sort", "pay", "--min-pay", "0").output
    assert "High pay" in out and "Low pay" not in out


def test_show_and_record(run):
    invoke, conn, prof, _ = run
    out = invoke("postings", "show", "2").output
    assert "High pay" in out and "pay: $250k" in out and "JD text" in out
    res = invoke("record", "2", "--version", "2026-12-01_python")
    assert res.exit_code == 0, res.output
    assert records.get(conn, 2)["resume_version"] == "2026-12-01_python"
    assert invoke("record", "2").exit_code == 1  # already recorded, needs --replace


def test_draft_email_is_off_by_default(run):
    invoke, _, prof, settings = run
    res = invoke("draft-email", "2", "--to", "sam@acme.example")
    assert res.exit_code == 1 and "off" in res.output
    settings.recruiter_drafts = True
    res = invoke("draft-email", "2", "--to", "sam@acme.example")
    assert res.exit_code == 0 and "not sent" in res.output
    assert (prof.data_dir / "drafts" / "2-sam-acme-example.eml").exists()


def test_tailored_resume_for_a_posting_beats_the_profile_resume(run, tmp_path):
    from jobbot.apply import driver

    _, conn, prof, settings = run
    t = prof.data_dir / "tailored"
    t.mkdir(parents=True)
    (t / "2-2026-12-01_python.pdf").write_bytes(b"%PDF t")
    row = driver.posting_row(conn, 2)
    assert (
        driver.Ctx(prof, settings, conn, None, row, "a@example.com").resume.name == "2-2026-12-01_python.pdf"
    )
    row = driver.posting_row(conn, 1)
    assert driver.Ctx(prof, settings, conn, None, row, "a@example.com").resume == prof.dir / "resume.pdf"
