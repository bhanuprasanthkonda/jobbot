"""Digest writer: snapshot test of the rendered file from a fixture DB, plus the
"missing 3 runs -> closed" and idempotency behaviours."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

from jobbot.digest import render_digest

TODAY = "2026-09-14"
EARLIER = "2026-09-10"


def _seed(conn) -> None:
    # New today, high fit, near home, a gap recorded, and a reason with a trailing ".;"
    # artefact (score.py already strips these at the source - the digest renderer strips
    # them too, defensively, since this row is seeded directly via SQL). discovered_at/
    # scored_at/posted_at are pinned explicitly (not left to the `datetime('now')` column
    # defaults) so the snapshot doesn't depend on the wall-clock date the test happens to
    # run on.
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, location,"
        " remote, near_home, salary_min, salary_max, apply_url, posted_at, discovered_at, first_seen)"
        " VALUES ('greenhouse','1','h1','queued','Acme','Senior Backend Engineer','Springfield, IL',"
        "0,1,140000,160000,'https://acme.example.com/1','2026-09-12',?,?)",
        (TODAY, TODAY),
    )
    conn.execute(
        "INSERT INTO scores (posting_id, model, prompt_version, fit, reasons, gaps, red_flags, scored_at)"
        " VALUES (1,'qwen',3,85,'[\"strong Python backend match.;\",\"salary above floor\"]',"
        "'[\"no Databricks experience\"]','[]',?)",
        (TODAY,),
    )
    # Still open from an earlier run: queued, first_seen before today, never marked seen.
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, location,"
        " remote, near_home, salary_min, salary_max, apply_url, posted_at, discovered_at, first_seen)"
        " VALUES ('lever','2','h2','queued','Beta Co','Backend Engineer','Remote',"
        "1,0,125000,145000,'https://beta.example.com/2','2026-09-08',?,?)",
        (EARLIER, EARLIER),
    )
    conn.execute(
        "INSERT INTO scores (posting_id, model, prompt_version, fit, reasons, gaps, red_flags, scored_at)"
        " VALUES (2,'qwen',3,72,'[\"Python match\"]','[]','[]',?)",
        (TODAY,),
    )
    # Queued but already marked seen -> must NOT appear in "still open".
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, discovered_at, first_seen, seen)"
        " VALUES ('lever','3','h3','queued',?,?,1)",
        (EARLIER, EARLIER),
    )
    conn.execute(
        "INSERT INTO scores (posting_id, model, prompt_version, fit, reasons, gaps, red_flags, scored_at)"
        " VALUES (3,'qwen',3,66,'[]','[]','[]',?)",
        (EARLIER,),
    )
    # Dropped, grouped by reason.
    for ext_id, reason in [("4", "location_not_us"), ("5", "location_not_us"), ("6", "no_sponsorship")]:
        conn.execute(
            "INSERT INTO postings (source, external_id, dedupe_hash, status, reason, discovered_at)"
            " VALUES ('greenhouse', ?, ?, 'rejected_filter', ?, ?)",
            (ext_id, f"h{ext_id}", reason, TODAY),
        )
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, discovered_at)"
        " VALUES ('greenhouse','7','h7','below_threshold',?)",
        (TODAY,),
    )


EXPECTED = """\
---
date: 2026-09-14
run_id: test-run-id
discovered: 5
filtered: 2
scored: 2
queued: 3
new_today: 1
---

# Job digest — 2026-09-14

## New today (fit ≥ 60)

| # | Fit | Company | Title | Where | Salary | Age | Why | Gaps | Link | Src |
|---:|---:|---|---|---|---|---:|---|---|---|---|
| 1 | 85 | Acme | Senior Backend Engineer | On-site · Springfield, IL ⭐ | $140k–$160k | 2d | strong Python backend match · salary above floor | no Databricks experience | [open](http://127.0.0.1:8787/p/example/job/1) | greenhouse |

## Still open from earlier runs

| # | Fit | Company | Title | Where | Salary | Age | Why | Gaps | Link | Src |
|---:|---:|---|---|---|---|---:|---|---|---|---|
| 1 | 72 | Beta Co | Backend Engineer | Remote | $125k–$145k | 6d | Python match | — | [open](http://127.0.0.1:8787/p/example/job/2) | lever |

## Dropped

<details>
<summary>3 rejected by filter, 1 scored below threshold, 0 score_failed, 0 duplicate, 0 closed</summary>

| Reason | Count |
|---|---|
| location_not_us | 2 |
| no_sponsorship | 1 |

</details>
"""


def _fixed_today(monkeypatch) -> None:
    class FixedDate(date):
        @classmethod
        def today(cls):
            return date(2026, 9, 14)

    # posting ages ("2d") come from datetime.now(), so freeze the clock too, not just the date
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 9, 14, 12, 0, tzinfo=UTC)

    import jobbot.digest as digest_mod

    monkeypatch.setattr(digest_mod, "date", FixedDate)
    monkeypatch.setattr(digest_mod, "datetime", FixedDatetime)


def test_render_digest_matches_snapshot(conn, monkeypatch, tmp_path):
    _seed(conn)
    _fixed_today(monkeypatch)

    path = render_digest(conn, tmp_path, score_threshold=60, profile_name="example", run_id="test-run-id")

    assert path == tmp_path / "Jobs" / "example" / "2026-09-14.md"
    assert path.read_text() == EXPECTED


def test_render_digest_writes_latest_copy(conn, monkeypatch, tmp_path):
    _seed(conn)
    _fixed_today(monkeypatch)

    path = render_digest(conn, tmp_path, score_threshold=60, profile_name="example", run_id="test-run-id")

    latest = tmp_path / "Jobs" / "example" / "_latest.md"
    assert latest.read_text() == path.read_text()


def test_render_digest_honours_digest_dir_template(conn, monkeypatch, tmp_path):
    _seed(conn)
    _fixed_today(monkeypatch)

    path = render_digest(
        conn, tmp_path, score_threshold=60, profile_name="other", digest_dir="Jobs/{profile}", run_id="x"
    )

    assert path == tmp_path / "Jobs" / "other" / "2026-09-14.md"


def test_render_digest_is_idempotent_same_day(conn, monkeypatch, tmp_path):
    _seed(conn)
    _fixed_today(monkeypatch)

    first = render_digest(
        conn, tmp_path, score_threshold=60, profile_name="example", run_id="run-a"
    ).read_text()
    second = render_digest(
        conn, tmp_path, score_threshold=60, profile_name="example", run_id="run-b"
    ).read_text()

    # Same content except the (deliberately non-idempotent) run_id label.
    strip_run_id = lambda t: "\n".join(ln for ln in t.splitlines() if not ln.startswith("run_id:"))  # noqa: E731
    assert strip_run_id(first) == strip_run_id(second)


def test_render_digest_creates_jobs_folder(conn, tmp_path: Path):
    path = render_digest(conn, tmp_path, score_threshold=60, profile_name="example")
    assert path.exists()
    assert (tmp_path / "Jobs" / "example").is_dir()


def test_render_digest_writes_all_jobs_file(conn, monkeypatch, tmp_path):
    _seed(conn)
    _fixed_today(monkeypatch)
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, discovered_at,"
        " first_seen) VALUES ('lever','8','h8','below_threshold','LowCo','Junior Analyst',?,?)",
        (TODAY, TODAY),
    )
    conn.execute(
        "INSERT INTO scores (posting_id, model, prompt_version, fit, reasons, gaps, red_flags, scored_at)"
        " VALUES (8,'qwen',3,30,'[]','[]','[]',?)",
        (TODAY,),
    )

    render_digest(conn, tmp_path, score_threshold=60, profile_name="example")

    text = (tmp_path / "Jobs" / "example" / "All jobs.md").read_text()
    queued_part, below_part = text.split("## Below threshold")
    assert "## Queued (fit ≥ 60) — 3" in queued_part and "Acme" in queued_part
    assert below_part.startswith(" — 1") and "LowCo" in below_part and "Acme" not in below_part
    # Link cell goes to the posting itself (apply_url), not the dashboard card.
    assert "(https://acme.example.com/1)" in queued_part and "/job/" not in text


def test_digest_table_renderer_self_check() -> None:
    from jobbot.digest import _demo

    _demo()  # raises AssertionError on failure


def test_render_digest_shows_cached_salary_estimate_and_floor_marker(conn, monkeypatch, tmp_path):
    from jobbot.salary import _cache_key, base

    _seed(conn)
    _fixed_today(monkeypatch)
    conn.execute("UPDATE postings SET salary_min = NULL, salary_max = NULL WHERE id = 1")
    slug, key = _cache_key("Acme", "Senior Backend Engineer", "ic")
    est = base.SalaryEstimate(low=150000, high=175000, kind="total", source="levels.fyi", fetched_at=TODAY)
    base.store_result(conn, slug, key, est, "levels.fyi")

    text = render_digest(conn, tmp_path, 60, "example", salary_floor=180000).read_text()

    assert "| ~$150k–$175k TC (levels.fyi) |" in text
    assert "⚠️ est. below floor · strong Python backend match" in text


def test_render_digest_links_levels_fyi_range_next_to_a_listed_salary(conn, monkeypatch, tmp_path):
    from jobbot.salary import _cache_key, base

    _seed(conn)  # posting 1 lists $140k-$160k
    _fixed_today(monkeypatch)
    url = "https://www.levels.fyi/companies/acme/salaries/software-engineer"
    est = base.SalaryEstimate(
        low=150000, high=175000, kind="total", source="levels.fyi", url=url, fetched_at=TODAY
    )
    base.store_result(conn, *_cache_key("Acme", "Senior Backend Engineer", "ic"), est, "levels.fyi")

    text = render_digest(conn, tmp_path, 60, "example", salary_floor=200000).read_text()

    assert f"| $140k–$160k · [~$150k–$175k TC (levels.fyi)]({url}) |" in text
    assert "est. below floor" not in text  # the listed salary decides, not the estimate


def test_digest_salary_cell_estimate_only_is_a_link_and_h1b_has_none():
    from jobbot.digest import _salary

    link = "https://www.levels.fyi/companies/acme/salaries/x"
    row = dict(salary_min=None, salary_max=None, salary_est=(150000, 175000, "base", "levels.fyi"))
    assert _salary({**row, "salary_est_url": link}) == f"[~$150k–$175k (levels.fyi)]({link})"
    h1b = dict(salary_min=None, salary_max=None, salary_est=(126000, 154000, "base", "H-1B LCA"))
    assert _salary({**h1b, "salary_est_url": None}) == "~$126k–$154k (H-1B LCA)"
    assert _salary(dict(salary_min=None, salary_max=None)) == "unknown"
