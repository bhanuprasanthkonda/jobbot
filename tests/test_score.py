"""Score stage tests, via the real Router + FakeProvider (no live oMLX calls)."""

from __future__ import annotations

import json
import sqlite3

from jobbot.config import CriteriaConfig, ModelsConfig
from jobbot.models.router import Router
from jobbot.resume import ResumeSummary
from jobbot.score import ScoringStats, fit_histogram, run_scoring, score_posting, trim_posting_text
from tests.conftest import FakeProvider


def cfg(mode: str = "local_only") -> ModelsConfig:
    return ModelsConfig.model_validate(
        {
            "mode": mode,
            "providers": {"omlx": {"type": "openai_compat", "base_url": "http://x/v1", "local": True}},
            "models": {"local": {"provider": "omlx", "model": "qwen", "max_tokens": 800}},
            "tasks": {"extract_requirements": ["local"], "score": ["local"]},
            "budgets": {"daily_usd_cap": 2.0, "warn_usd": 1.0},
        }
    )


def make_router(conn, prompts, local: FakeProvider) -> Router:
    return Router(cfg(), prompts, conn, {"omlx": local})


def criteria(**overrides) -> CriteriaConfig:
    base = {"salary_floor": 120_000}
    base.update(overrides)
    return CriteriaConfig.model_validate(base)


def resume_summary() -> ResumeSummary:
    return ResumeSummary(headline="Software engineer, 6y", years_total=6)


def insert_posting(conn: sqlite3.Connection, **overrides) -> sqlite3.Row:
    fields = dict(
        title="Backend Engineer",
        company="Acme",
        location="Remote",
        description="Build backend APIs in Python.",
        requirements=None,
    )
    fields.update(overrides)
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, title, company, location,"
        " description, requirements) VALUES ('greenhouse', ?, ?, 'filtered', ?, ?, ?, ?, ?)",
        (
            fields.get("external_id", "1"),
            fields.get("external_id", "1"),
            fields["title"],
            fields["company"],
            fields["location"],
            fields["description"],
            fields["requirements"],
        ),
    )
    return conn.execute(
        "SELECT * FROM postings WHERE external_id = ?", (fields.get("external_id", "1"),)
    ).fetchone()


EXTRACT_GOOD = json.dumps(
    {
        "function": "backend",
        "seniority": "ic",
        "salary_min": 120000,
        "salary_max": 150000,
        "remote": "remote",
        "location_us": True,
        "must_have": ["Python"],
        "nice_to_have": [],
        "systems": ["Python"],
        "years_required": 3,
        "clearance_required": False,
        "contract": False,
        "staffing_agency": False,
    }
)
SCORE_GOOD_HIGH = json.dumps(
    {"fit": 82, "confidence": 0.9, "reasons": ["matches Python backend"], "gaps": [], "red_flags": []}
)
SCORE_GOOD_LOW = json.dumps(
    {"fit": 40, "confidence": 0.9, "reasons": ["seniority mismatch"], "gaps": ["senior"], "red_flags": []}
)


def test_trim_posting_text_caps_description_and_orders_fields():
    text = trim_posting_text(title="T", company="C", requirements="R", description="x" * 3000)
    assert text.startswith("T\nC\nR\n")
    assert len(text) < 1520  # head + capped 1500-char description


def test_trim_posting_text_skips_missing_fields():
    text = trim_posting_text(title="T", company=None, requirements=None, description="d")
    assert text == "T\nd"


def test_score_posting_queues_above_threshold(conn, prompts):
    local = FakeProvider([EXTRACT_GOOD, SCORE_GOOD_HIGH])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn)
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)

    updated = conn.execute(
        "SELECT status, function, seniority FROM postings WHERE id = ?", (row["id"],)
    ).fetchone()
    assert updated["status"] == "queued"
    assert updated["function"] == "backend"
    score_row = conn.execute(
        "SELECT fit, model, prompt_version FROM scores WHERE posting_id = ?", (row["id"],)
    ).fetchone()
    assert score_row["fit"] == 82 and score_row["model"] == "qwen"
    assert stats.scored == 1 and stats.queued == 1 and stats.below_threshold == 0


def test_score_posting_below_threshold(conn, prompts):
    local = FakeProvider([EXTRACT_GOOD, SCORE_GOOD_LOW])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn)
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)

    updated = conn.execute("SELECT status FROM postings WHERE id = ?", (row["id"],)).fetchone()
    assert updated["status"] == "below_threshold"
    assert stats.below_threshold == 1 and stats.queued == 0


def test_score_posting_marks_score_failed_when_extraction_never_validates(conn, prompts):
    # local_only mode, no cloud rung: one retry inside the router, then the ladder is exhausted
    local = FakeProvider(["not json", "still not json"])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn)
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)

    updated = conn.execute("SELECT status, reason FROM postings WHERE id = ?", (row["id"],)).fetchone()
    assert updated["status"] == "score_failed"
    assert updated["reason"]
    assert stats.score_failed == 1 and stats.scored == 0
    assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 0


def test_score_posting_marks_score_failed_when_scoring_never_validates(conn, prompts):
    local = FakeProvider([EXTRACT_GOOD, "not json", "still not json"])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn)
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)

    updated = conn.execute("SELECT status FROM postings WHERE id = ?", (row["id"],)).fetchone()
    assert updated["status"] == "score_failed"
    assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 0


def test_score_posting_never_escalates_to_cloud_in_local_only(conn, prompts):
    # ladder has no cloud rung at all in this test's cfg(), so a NeedsHuman here proves the
    # router genuinely never had a paid model available - not just that one wasn't called
    local = FakeProvider(["bad", "bad"])
    router = make_router(conn, prompts, local)
    assert router.ladder("score") == ["local"]
    assert router.ladder("extract_requirements") == ["local"]


def test_run_scoring_processes_all_filtered_postings_and_skips_others(conn, prompts):
    local = FakeProvider([EXTRACT_GOOD, SCORE_GOOD_HIGH, EXTRACT_GOOD, SCORE_GOOD_LOW])
    router = make_router(conn, prompts, local)
    insert_posting(conn, external_id="1")
    insert_posting(conn, external_id="2")
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, title)"
        " VALUES ('greenhouse','3','h3','rejected_filter','X')"
    )

    stats = run_scoring(conn, router, resume_summary(), criteria(), score_threshold=60)

    assert stats.scored == 2 and stats.queued == 1 and stats.below_threshold == 1
    untouched = conn.execute("SELECT status FROM postings WHERE external_id = '3'").fetchone()
    assert untouched["status"] == "rejected_filter"


def test_run_scoring_respects_limit(conn, prompts):
    local = FakeProvider([EXTRACT_GOOD, SCORE_GOOD_HIGH])
    router = make_router(conn, prompts, local)
    insert_posting(conn, external_id="1")
    insert_posting(conn, external_id="2")

    stats = run_scoring(conn, router, resume_summary(), criteria(), score_threshold=60, limit=1)

    assert stats.scored == 1
    remaining = conn.execute("SELECT status FROM postings WHERE external_id = '2'").fetchone()
    assert remaining["status"] == "filtered"  # untouched, limit=1 only processed the first


# --- S5: must-have fit caps, reason cleanup, salary fallback, fits/histogram, re-score on
# prompt version bump ------------------------------------------------------------------------

SCORE_ONE_MISSING = json.dumps(
    {
        "fit": 95,  # the model ignored the cap - code must still enforce it
        "confidence": 0.9,
        "reasons": ["matches Python backend.;"],
        "gaps": ["no Kubernetes"],
        "red_flags": [],
        "must_haves": [
            {"req": "Python", "status": "met"},
            {"req": "FastAPI", "status": "met"},
            {"req": "Kubernetes", "status": "missing"},
        ],
    }
)
SCORE_TWO_MISSING = json.dumps(
    {
        "fit": 90,
        "confidence": 0.9,
        "reasons": ["partial match"],
        "gaps": [],
        "red_flags": [],
        "must_haves": [
            {"req": "Python", "status": "met"},
            {"req": "Kubernetes", "status": "missing"},
            {"req": "GraphQL", "status": "missing"},
        ],
    }
)


def test_score_posting_caps_fit_when_one_must_have_missing(conn, prompts):
    local = FakeProvider([EXTRACT_GOOD, SCORE_ONE_MISSING])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn)
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)

    score_row = conn.execute("SELECT fit FROM scores WHERE posting_id = ?", (row["id"],)).fetchone()
    assert score_row["fit"] == 84  # capped from the model's 95


def test_score_posting_caps_fit_when_two_must_haves_missing(conn, prompts):
    local = FakeProvider([EXTRACT_GOOD, SCORE_TWO_MISSING])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn)
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)

    score_row = conn.execute("SELECT fit FROM scores WHERE posting_id = ?", (row["id"],)).fetchone()
    assert score_row["fit"] == 69  # capped from the model's 90


def test_score_posting_strips_trailing_artefacts_from_reasons_and_gaps(conn, prompts):
    local = FakeProvider([EXTRACT_GOOD, SCORE_ONE_MISSING])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn)
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)

    score_row = conn.execute("SELECT reasons FROM scores WHERE posting_id = ?", (row["id"],)).fetchone()
    assert json.loads(score_row["reasons"]) == ["matches Python backend"]


def test_score_posting_records_fit_in_stats_for_histogram(conn, prompts):
    local = FakeProvider([EXTRACT_GOOD, SCORE_GOOD_HIGH])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn)
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)
    assert stats.fits == [82]


def test_fit_histogram_buckets_by_tens():
    lines = fit_histogram([82, 85, 40, 92])
    assert lines[8].startswith(" 80-89")  # index 8 = the 80-89 bucket
    assert "2" in lines[8]
    assert lines[4].startswith(" 40-49")
    assert "1" in lines[4]


EXTRACT_WITH_SALARY = json.dumps(
    {
        "function": "backend",
        "seniority": "ic",
        "salary_min": 150000,
        "salary_max": 180000,
        "remote": "remote",
        "location_us": True,
        "must_have": ["Python"],
        "nice_to_have": [],
        "systems": ["Python"],
        "years_required": 3,
        "clearance_required": False,
        "contract": False,
        "staffing_agency": False,
    }
)


def test_score_posting_backfills_salary_from_model_when_tier0_found_none(conn, prompts):
    local = FakeProvider([EXTRACT_WITH_SALARY, SCORE_GOOD_HIGH])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn)  # no salary_min/max set by the filter stage
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)

    updated = conn.execute(
        "SELECT salary_min, salary_max FROM postings WHERE id = ?", (row["id"],)
    ).fetchone()
    assert updated["salary_min"] == 150000 and updated["salary_max"] == 180000


def test_score_posting_never_overwrites_tier0_salary(conn, prompts):
    local = FakeProvider([EXTRACT_WITH_SALARY, SCORE_GOOD_HIGH])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn, external_id="1")
    conn.execute("UPDATE postings SET salary_min=100000, salary_max=110000 WHERE id=?", (row["id"],))
    row = conn.execute("SELECT * FROM postings WHERE id=?", (row["id"],)).fetchone()
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)

    updated = conn.execute(
        "SELECT salary_min, salary_max FROM postings WHERE id = ?", (row["id"],)
    ).fetchone()
    assert updated["salary_min"] == 100000 and updated["salary_max"] == 110000


def test_run_scoring_rescopes_already_scored_postings_on_prompt_version_bump(conn, vault):
    from jobbot.models.prompts import PromptStore

    v1_prompts = PromptStore(vault)  # conftest's Scorer.md fixture is version 3
    router = make_router(conn, v1_prompts, FakeProvider([EXTRACT_GOOD, SCORE_GOOD_HIGH]))
    row = insert_posting(conn, external_id="1")
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)
    conn.execute("UPDATE postings SET status='queued' WHERE id=?", (row["id"],))

    # bump the vault's Scorer.md to a new version - a re-score should now pick this posting
    # back up even though its status has moved past 'filtered'.
    scorer_path = vault / "Prompts" / "Runtime" / "Scorer.md"
    scorer_path.write_text(scorer_path.read_text().replace("version: 3", "version: 4"))
    v2_prompts = PromptStore(vault)
    router2 = make_router(conn, v2_prompts, FakeProvider([EXTRACT_GOOD, SCORE_GOOD_LOW]))

    stats2 = run_scoring(conn, router2, resume_summary(), criteria(), score_threshold=60)

    assert stats2.scored == 1
    scores = conn.execute(
        "SELECT prompt_version, fit FROM scores WHERE posting_id = ? ORDER BY prompt_version", (row["id"],)
    ).fetchall()
    assert [dict(s) for s in scores] == [
        {"prompt_version": 3, "fit": 82},
        {"prompt_version": 4, "fit": 40},
    ]
    assert conn.execute("SELECT status FROM postings WHERE id=?", (row["id"],)).fetchone()["status"] == (
        "below_threshold"
    )


def test_run_scoring_prints_progress_every_10_postings(conn, prompts, capsys):
    replies = []
    for _ in range(12):
        replies += [EXTRACT_GOOD, SCORE_GOOD_HIGH]
    local = FakeProvider(replies)
    router = make_router(conn, prompts, local)
    for n in range(12):
        insert_posting(conn, external_id=str(n))

    stats = run_scoring(conn, router, resume_summary(), criteria(), score_threshold=60)

    assert stats.scored == 12
    out = capsys.readouterr().out
    assert "scoring 10/12" in out
    assert "scoring 12/12" in out


def test_run_scoring_prints_nothing_when_no_postings(conn, prompts, capsys):
    router = make_router(conn, prompts, FakeProvider([]))
    stats = run_scoring(conn, router, resume_summary(), criteria(), score_threshold=60)
    assert stats.scored == 0
    assert capsys.readouterr().out == ""


def test_run_scoring_does_not_rescope_a_posting_already_scored_at_current_version(conn, prompts):
    local = FakeProvider([EXTRACT_GOOD, SCORE_GOOD_HIGH])
    router = make_router(conn, prompts, local)
    row = insert_posting(conn, external_id="1")
    stats = ScoringStats()
    score_posting(router, conn, row, resume_summary(), criteria(), score_threshold=60, stats=stats)
    conn.execute("UPDATE postings SET status='queued' WHERE id=?", (row["id"],))

    stats2 = run_scoring(conn, router, resume_summary(), criteria(), score_threshold=60)
    assert stats2.scored == 0
