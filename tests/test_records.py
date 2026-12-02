from __future__ import annotations

from jobbot import records


def _posting(conn, pid=1):
    conn.execute(
        "INSERT INTO postings (id, source, external_id, dedupe_hash, status, company, title, url,"
        " apply_url, description, requirements) VALUES (?, 'lever', ?, ?, 'queued', 'Acme', 'SWE',"
        " 'https://jobs.example.com/1', 'https://jobs.example.com/1/apply', 'Build things.', 'Python')",
        (pid, str(pid), f"h{pid}"),
    )


def test_record_snapshots_jd_url_resume_and_letter(conn, tmp_path):
    _posting(conn)
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF v1")
    assert records.record(conn, tmp_path / "data", 1, resume=resume, cover_letter="Hi.")
    r = records.get(conn, 1)
    assert r["posting_url"] == "https://jobs.example.com/1/apply"
    assert r["jd_text"] == "Build things.\n\nPython"
    assert r["cover_letter"] == "Hi." and r["submitted_at"]
    assert r["resume_version"].startswith("resume@") and r["resume_sha256"].startswith(
        r["resume_version"][7:]
    )
    stored = tmp_path / "data" / "resumes" / f"{r['resume_sha256'][:12]}-resume.pdf"
    assert r["resume_file"] == str(stored) and stored.read_bytes() == b"%PDF v1"


def test_first_record_wins_and_old_resume_files_survive(conn, tmp_path):
    _posting(conn)
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF v1")
    records.record(conn, tmp_path, 1, resume=resume)
    first = records.get(conn, 1)["resume_file"]
    resume.write_bytes(b"%PDF v2")  # profile resume edited later
    assert not records.record(conn, tmp_path, 1, resume=resume)  # automatic path: kept
    assert records.get(conn, 1)["resume_file"] == first
    assert records.record(conn, tmp_path, 1, resume=resume, version="v2", replace=True)
    r = records.get(conn, 1)
    assert r["resume_version"] == "v2" and r["resume_file"] != first
    assert open(first, "rb").read() == b"%PDF v1"  # never overwritten


def test_record_unknown_posting_is_refused(conn, tmp_path):
    assert not records.record(conn, tmp_path, 99)
