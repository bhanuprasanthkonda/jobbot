"""End-to-end: adapters -> filter -> cross-source dedupe -> db, via a mocked httpx client
(no live network calls, per CLAUDE.md). Exercises jobbot/discover/pipeline.py."""

from __future__ import annotations

import httpx

from jobbot.config import CriteriaConfig, SourcesConfig
from jobbot.discover import pipeline

GH_JOBS = """
{"jobs": [{
    "id": 111, "absolute_url": "https://acme.example.com/jobs/111",
    "updated_at": "2026-01-01T00:00:00Z", "location": {"name": "Austin, TX"},
    "title": "Senior Demand Planner",
    "content": "<p>Own the S&amp;OP process. $120,000-$150,000.</p>"
}]}
"""

# Same (company, title, city) as the Greenhouse posting above -> fuzzy dedupe should collide.
ADZUNA_RESULTS = """
{"results": [{
    "id": "999", "title": "Senior Demand Planner",
    "company": {"display_name": "Acme"}, "location": {"display_name": "Austin, TX"},
    "description": "Aggregator copy of the same posting.",
    "redirect_url": "https://adzuna.example.com/details/999"
}]}
"""

REJECTED_GH_JOBS = """
{"jobs": [{
    "id": 222, "absolute_url": "https://beta.example.com/jobs/222",
    "location": {"name": "London, United Kingdom"},
    "title": "Senior Demand Planner",
    "content": "<p>Not a US role.</p>"
}]}
"""


def _client_factory(routes: dict[tuple, str]):
    def handler(request: httpx.Request) -> httpx.Response:
        key = (request.method, request.url.host, request.url.path)
        body = routes.get(key)
        return httpx.Response(200, text=body) if body else httpx.Response(404, text="{}")

    def factory(timeout: float = 20.0) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    return factory


def criteria() -> CriteriaConfig:
    return CriteriaConfig.model_validate(
        {
            "functions": ["planning"],
            "salary_floor": 100_000,
            "keep_if_salary_unknown": True,
            # fixtures below use a fixed 2026-01-01 posted_at; these tests aren't about
            # posting age, so disable that filter here rather than chase the calendar.
            "max_age_days": 36_500,
            "exclude": {"contract": 0, "clearance": True},
            "queries": ["demand planner"],
        }
    )


def sources_cfg() -> SourcesConfig:
    return SourcesConfig.model_validate(
        {
            "companies": [{"name": "Acme", "ats": "greenhouse", "slug": "acme"}],
            "aggregators": {"adzuna": {"enabled": True, "country": "us"}},
        }
    )


def test_run_discovery_filters_dedupes_and_upserts_company(conn, monkeypatch, tmp_path):
    routes = {
        ("GET", "boards-api.greenhouse.io", "/v1/boards/acme/jobs"): GH_JOBS,
        ("GET", "api.adzuna.com", "/v1/api/jobs/us/search/1"): ADZUNA_RESULTS,
    }
    monkeypatch.setattr(pipeline, "build_http_client", _client_factory(routes))

    stats = pipeline.run_discovery(
        conn,
        criteria=criteria(),
        sources_cfg=sources_cfg(),
        env={"ADZUNA_APP_ID": "x", "ADZUNA_APP_KEY": "y"},
        cache_dir=tmp_path / "cache",
    )

    assert stats.fetched == 2
    assert stats.filtered == 1
    assert stats.skipped_duplicate == 1
    assert stats.rejected == 0

    rows = {r["source"]: r for r in conn.execute("SELECT * FROM postings ORDER BY source")}
    assert rows["greenhouse"]["status"] == "filtered"
    assert rows["greenhouse"]["salary_min"] == 120_000 and rows["greenhouse"]["salary_max"] == 150_000
    # the aggregator's copy of the same job loses to the real ATS record
    assert rows["adzuna"]["status"] == "skipped"
    assert rows["adzuna"]["reason"] == "duplicate_of:greenhouse:111"

    company = conn.execute("SELECT * FROM companies WHERE name = 'Acme'").fetchone()
    assert company["ats_type"] == "greenhouse" and company["ats_slug"] == "acme"


BETA_GH_JOBS = """
{"jobs": [{
    "id": 333, "absolute_url": "https://beta.example.com/jobs/333",
    "updated_at": "2026-01-01T00:00:00Z", "location": {"name": "Austin, TX"},
    "title": "Senior Demand Planner",
    "content": "<p>Own the S&amp;OP process. $120,000-$150,000.</p>"
}]}
"""


def test_run_discovery_survives_one_board_timeout(conn, monkeypatch, tmp_path):
    # A transport error (timeout, connection reset, ...) from one company's board must not
    # abort the whole discovery transaction - it should be logged and the run should continue
    # to fetch and store the next company's postings.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io" and "/acme/" in request.url.path:
            raise httpx.ReadTimeout("The read operation timed out", request=request)
        if request.url.host == "boards-api.greenhouse.io" and "/beta/" in request.url.path:
            return httpx.Response(200, text=BETA_GH_JOBS)
        return httpx.Response(404, text="{}")

    def factory(timeout: float = 20.0) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(pipeline, "build_http_client", factory)
    cfg = SourcesConfig.model_validate(
        {
            "companies": [
                {"name": "Acme", "ats": "greenhouse", "slug": "acme"},
                {"name": "Beta", "ats": "greenhouse", "slug": "beta"},
            ]
        }
    )

    stats = pipeline.run_discovery(
        conn, criteria=criteria(), sources_cfg=cfg, env={}, cache_dir=tmp_path / "cache"
    )

    assert len(stats.errors) == 1 and "Acme" in stats.errors[0] and "ReadTimeout" in stats.errors[0]
    row = conn.execute("SELECT * FROM postings WHERE source = 'greenhouse'").fetchone()
    assert row["company"] == "Beta"


def test_run_discovery_rejects_non_us_posting(conn, monkeypatch, tmp_path):
    cfg = SourcesConfig.model_validate({"companies": [{"name": "Beta", "ats": "greenhouse", "slug": "beta"}]})
    routes = {("GET", "boards-api.greenhouse.io", "/v1/boards/beta/jobs"): REJECTED_GH_JOBS}
    monkeypatch.setattr(pipeline, "build_http_client", _client_factory(routes))

    stats = pipeline.run_discovery(
        conn, criteria=criteria(), sources_cfg=cfg, env={}, cache_dir=tmp_path / "cache"
    )

    assert stats.rejected == 1 and stats.filtered == 0
    row = conn.execute("SELECT status, reason FROM postings WHERE source = 'greenhouse'").fetchone()
    assert row["status"] == "rejected_filter" and row["reason"] == "location_not_us"


def test_run_discovery_dry_run_does_not_persist(conn, monkeypatch, tmp_path):
    routes = {("GET", "boards-api.greenhouse.io", "/v1/boards/acme/jobs"): GH_JOBS}
    monkeypatch.setattr(pipeline, "build_http_client", _client_factory(routes))
    cfg = SourcesConfig.model_validate({"companies": [{"name": "Acme", "ats": "greenhouse", "slug": "acme"}]})

    stats = pipeline.run_discovery(
        conn, criteria=criteria(), sources_cfg=cfg, env={}, cache_dir=tmp_path / "cache", dry_run=True
    )

    assert stats.filtered == 1  # the run itself worked...
    assert conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0] == 0  # ...but nothing was saved


def test_run_discovery_second_pass_does_not_reset_advanced_status(conn, monkeypatch, tmp_path):
    routes = {("GET", "boards-api.greenhouse.io", "/v1/boards/acme/jobs"): GH_JOBS}
    monkeypatch.setattr(pipeline, "build_http_client", _client_factory(routes))
    cfg = SourcesConfig.model_validate({"companies": [{"name": "Acme", "ats": "greenhouse", "slug": "acme"}]})

    pipeline.run_discovery(conn, criteria=criteria(), sources_cfg=cfg, env={}, cache_dir=tmp_path / "cache")
    conn.execute("UPDATE postings SET status = 'queued' WHERE source = 'greenhouse'")

    pipeline.run_discovery(conn, criteria=criteria(), sources_cfg=cfg, env={}, cache_dir=tmp_path / "cache")

    row = conn.execute("SELECT status FROM postings WHERE source = 'greenhouse'").fetchone()
    assert row["status"] == "queued"  # discovery refreshed fields but never re-ran the filter


GH_JOBS_NO_SALARY = """
{"jobs": [{
    "id": 111, "absolute_url": "https://acme.example.com/jobs/111",
    "updated_at": "2026-01-01T00:00:00Z", "location": {"name": "Austin, TX"},
    "title": "Senior Demand Planner",
    "content": "<p>Own the S&amp;OP process. Compensation per level and location.</p>"
}]}
"""

GH_JOBS_SALARY_ADDED_LATER = GH_JOBS  # same posting, content now includes a range


def test_run_discovery_backfills_salary_on_refresh_without_rerunning_filter(conn, monkeypatch, tmp_path):
    # S5: a posting's pay range sometimes only shows up in a later re-fetch of the same
    # source. Discovery must pick that up (Tier 0, no LLM call) without re-running exclusion
    # logic on a posting that already advanced past 'filtered'.
    cfg = SourcesConfig.model_validate({"companies": [{"name": "Acme", "ats": "greenhouse", "slug": "acme"}]})

    monkeypatch.setattr(
        pipeline, "build_http_client",
        _client_factory({("GET", "boards-api.greenhouse.io", "/v1/boards/acme/jobs"): GH_JOBS_NO_SALARY}),
    )  # fmt: skip
    pipeline.run_discovery(conn, criteria=criteria(), sources_cfg=cfg, env={}, cache_dir=tmp_path / "cache")
    row = conn.execute("SELECT salary_min, salary_max FROM postings WHERE source = 'greenhouse'").fetchone()
    assert row["salary_min"] is None and row["salary_max"] is None
    conn.execute("UPDATE postings SET status = 'queued' WHERE source = 'greenhouse'")

    routes = {("GET", "boards-api.greenhouse.io", "/v1/boards/acme/jobs"): GH_JOBS_SALARY_ADDED_LATER}
    monkeypatch.setattr(pipeline, "build_http_client", _client_factory(routes))
    # a fresh cache dir: same URL as the first call, but the on-disk ResponseCache would
    # otherwise serve the first run's (salary-less) cached body within its 6h TTL - this test
    # is about the backfill logic, not cache expiry.
    stats = pipeline.run_discovery(
        conn, criteria=criteria(), sources_cfg=cfg, env={}, cache_dir=tmp_path / "cache2"
    )

    row = conn.execute(
        "SELECT status, salary_min, salary_max FROM postings WHERE source = 'greenhouse'"
    ).fetchone()
    assert row["status"] == "queued"  # untouched - only the salary columns were backfilled
    assert row["salary_min"] == 120_000 and row["salary_max"] == 150_000
    assert stats.salary_backfilled == 1
