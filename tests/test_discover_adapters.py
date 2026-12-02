"""Adapter tests against recorded fixtures (tests/fixtures/discover/*.json) via
httpx.MockTransport — no live network calls, per CLAUDE.md."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from jobbot.config import CompanyCfg
from jobbot.discover.adzuna import AdzunaSource
from jobbot.discover.ashby import AshbySource
from jobbot.discover.base import Blocked, RateLimiter, ResponseCache, dedupe_hash, strip_html
from jobbot.discover.greenhouse import GreenhouseSource
from jobbot.discover.jsearch import JSearchSource, QuotaExceeded
from jobbot.discover.lever import LeverSource
from jobbot.discover.smartrecruiters import SmartRecruitersSource
from jobbot.discover.workday import WorkdaySource

FIXTURES = Path(__file__).parent / "fixtures" / "discover"


def load(name: str) -> str:
    return (FIXTURES / name).read_text()


def make_client(routes: dict[tuple[str, str], str], call_log: list | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if call_log is not None:
            call_log.append((request.method, request.url.path))
        body = routes.get((request.method, request.url.path))
        if body is None:
            return httpx.Response(404, text='{"error": "not found"}')
        return httpx.Response(200, text=body)

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def cache(tmp_path: Path) -> ResponseCache:
    return ResponseCache(tmp_path / "cache")


@pytest.fixture
def limiter() -> RateLimiter:
    return RateLimiter(min_interval_s=0)


def test_greenhouse_adapter(cache, limiter):
    company = CompanyCfg(name="Acme", ats="greenhouse", slug="acme")
    http = make_client({("GET", "/v1/boards/acme/jobs"): load("greenhouse_jobs.json")})
    postings = GreenhouseSource(company, http, cache, limiter).fetch()
    assert len(postings) == 1
    p = postings[0]
    assert p.source == "greenhouse" and p.ats_type == "greenhouse"
    assert p.external_id == "8172487"
    assert p.title == "Senior Demand Planner"
    assert p.location == "Austin, TX"
    assert p.apply_url == "https://acme.example.com/jobs/search?gh_jid=8172487"
    # entity-encoded content is fully unescaped and detagged; "&OP" is real text, not an entity
    assert "<" not in p.description and "&amp;" not in p.description
    assert "Own the S&OP process" in p.description
    assert "$120,000 - $150,000" in p.description


def test_lever_adapter(cache, limiter):
    company = CompanyCfg(name="Acme", ats="lever", slug="acme")
    http = make_client({("GET", "/v0/postings/acme"): load("lever_postings.json")})
    postings = LeverSource(company, http, cache, limiter).fetch()
    assert len(postings) == 1
    p = postings[0]
    assert p.external_id == "abc-123"
    assert p.title == "Strategic Sourcing Manager"
    assert p.location == "Chicago, IL"
    assert p.apply_url == "https://jobs.lever.co/acme/abc-123/apply"
    assert "Lead strategic sourcing" in p.description
    assert "7+ years sourcing" in p.description  # from the `lists` requirements block


def test_ashby_adapter(cache, limiter):
    company = CompanyCfg(name="Acme", ats="ashby", slug="acme")
    http = make_client({("GET", "/posting-api/job-board/acme"): load("ashby_jobs.json")})
    postings = AshbySource(company, http, cache, limiter).fetch()
    assert len(postings) == 1
    p = postings[0]
    assert p.external_id == "34413f8d-26bf-4bbc-8ade-eb309a0e2245"
    assert p.remote is False
    assert p.apply_url == "https://jobs.ashbyhq.com/acme/34413f8d/application"
    assert "Run the distribution center" in p.description


def test_smartrecruiters_adapter_fetches_detail_per_posting(cache, limiter):
    company = CompanyCfg(name="Acme", ats="smartrecruiters", id="Acme")
    calls: list = []
    http = make_client(
        {
            ("GET", "/v1/companies/Acme/postings"): load("smartrecruiters_list.json"),
            ("GET", "/v1/companies/Acme/postings/744000149110069"): load("smartrecruiters_detail.json"),
        },
        call_log=calls,
    )
    postings = SmartRecruitersSource(company, http, cache, limiter).fetch()
    assert len(postings) == 1
    p = postings[0]
    assert p.external_id == "744000149110069"
    assert p.title == "Category Manager, Procurement"
    assert p.location == "Denver, us"
    assert p.apply_url.endswith("?oga=true")
    assert "Own category strategy" in p.description
    assert "5+ years in strategic sourcing" in p.description
    assert ("GET", "/v1/companies/Acme/postings/744000149110069") in calls


def test_workday_adapter_fetches_detail_per_posting(cache, limiter):
    company = CompanyCfg(name="Acme", ats="workday", tenant="acme", wd="wd5", site="acmecareers")
    detail_path = "/wday/cxs/acme/acmecareers/job/Distribution-Center/Supply-Chain-Planner_R0001234"
    http = make_client(
        {
            ("POST", "/wday/cxs/acme/acmecareers/jobs"): load("workday_list.json"),
            ("GET", detail_path): load("workday_detail.json"),
        }
    )
    postings = WorkdaySource(company, http, cache, limiter).fetch()
    assert len(postings) == 1
    p = postings[0]
    assert p.external_id == "R0001234"
    assert p.title == "Supply Chain Planner"
    assert p.location == "Bentonville, AR"
    assert p.apply_url == (
        "https://acme.wd5.myworkdayjobs.com/acmecareers/job/Distribution-Center/Supply-Chain-Planner_R0001234"
    )
    # double-entity-encoded description, same as Greenhouse
    assert "<" not in p.description and "&amp;" not in p.description
    assert "Plan inventory flow" in p.description


def test_workday_adapter_no_queries_makes_single_empty_search(cache, limiter):
    """No queries (None/empty) -> today's unchanged behaviour: one POST, searchText=""."""
    company = CompanyCfg(name="Acme", ats="workday", tenant="acme", wd="wd5", site="acmecareers")
    detail_path = "/wday/cxs/acme/acmecareers/job/Distribution-Center/Supply-Chain-Planner_R0001234"
    calls: list = []
    http = make_client(
        {
            ("POST", "/wday/cxs/acme/acmecareers/jobs"): load("workday_list.json"),
            ("GET", detail_path): load("workday_detail.json"),
        },
        call_log=calls,
    )
    postings = WorkdaySource(company, http, cache, limiter).fetch()
    assert len(postings) == 1
    post_calls = [c for c in calls if c[0] == "POST"]
    assert len(post_calls) == 1


def test_workday_adapter_searches_once_per_query_and_dedupes(cache, limiter):
    company = CompanyCfg(name="Acme", ats="workday", tenant="acme", wd="wd5", site="acmecareers")
    shared = {
        "title": "Supply Chain Planner",
        "externalPath": "/job/Distribution-Center/Supply-Chain-Planner_R0001234",
        "locationsText": "Bentonville, AR",
        "bulletFields": ["R0001234"],
    }
    other = {
        "title": "Demand Planning Manager",
        "externalPath": "/job/HQ/Demand-Planning-Manager_R0005678",
        "locationsText": "Bentonville, AR",
        "bulletFields": ["R0005678"],
    }
    listing_by_query = {
        "supply chain manager": json.dumps({"jobPostings": [shared]}),
        "demand planning manager": json.dumps({"jobPostings": [shared, other]}),
    }
    detail_by_path = {
        "/wday/cxs/acme/acmecareers/job/Distribution-Center/Supply-Chain-Planner_R0001234": load(
            "workday_detail.json"
        ),
        "/wday/cxs/acme/acmecareers/job/HQ/Demand-Planning-Manager_R0005678": json.dumps(
            {"jobPostingInfo": {"title": "Demand Planning Manager", "jobDescription": "Plan demand."}}
        ),
    }
    calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            search_text = json.loads(request.content)["searchText"]
            return httpx.Response(200, text=listing_by_query[search_text])
        return httpx.Response(200, text=detail_by_path[request.url.path])

    http = httpx.Client(transport=httpx.MockTransport(handler))
    postings = WorkdaySource(
        company, http, cache, limiter, queries=["supply chain manager", "demand planning manager"]
    ).fetch()

    post_calls = [c for c in calls if c[0] == "POST"]
    get_calls = [c for c in calls if c[0] == "GET"]
    assert len(post_calls) == 2  # one search POST per query
    assert len(get_calls) == 2  # one detail GET per unique posting, not per query hit
    external_ids = [p.external_id for p in postings]
    assert sorted(external_ids) == ["R0001234", "R0005678"]
    assert len(external_ids) == len(set(external_ids))  # no duplicates


def test_adzuna_adapter(cache, limiter):
    http = make_client({("GET", "/v1/api/jobs/us/search/1"): load("adzuna_results.json")})
    postings = AdzunaSource("transportation manager", "app_id", "app_key", http, cache, limiter).fetch()
    assert len(postings) == 1
    p = postings[0]
    assert p.source == "adzuna" and p.ats_type is None  # discovery only, not a real ATS
    assert p.company == "Acme Logistics"
    assert p.salary_min == 105000 and p.salary_max == 125000
    assert p.apply_url == "https://www.adzuna.com/details/999888777"


def test_jsearch_adapter(cache, limiter, tmp_path):
    http = make_client({("GET", "/search"): load("jsearch_results.json")})
    postings = JSearchSource(
        "procurement manager",
        "rapidapi_key",
        http,
        cache,
        limiter,
        max_requests_per_day=6,
        quota_dir=tmp_path,
    ).fetch()
    assert len(postings) == 1
    p = postings[0]
    assert p.company == "Acme Manufacturing"
    assert p.location == "Detroit, MI, US"
    assert p.salary_min == 115000 and p.salary_max == 140000


def test_jsearch_quota_guard_blocks_after_limit(cache, limiter, tmp_path):
    http = make_client({("GET", "/search"): load("jsearch_results.json")})
    src = JSearchSource("x", "key", http, cache, limiter, max_requests_per_day=1, quota_dir=tmp_path)
    src.fetch()  # 1st call: consumes the daily quota
    src2 = JSearchSource("y", "key", http, cache, limiter, max_requests_per_day=1, quota_dir=tmp_path)
    with pytest.raises(QuotaExceeded):
        src2.fetch()  # different query -> not a cache hit -> quota is enforced


def test_jsearch_cache_hit_does_not_cost_quota(cache, limiter, tmp_path):
    http = make_client({("GET", "/search"): load("jsearch_results.json")})
    src = JSearchSource("x", "key", http, cache, limiter, max_requests_per_day=1, quota_dir=tmp_path)
    src.fetch()
    src.fetch()  # same query -> cache hit -> quota not touched, no QuotaExceeded


# --- base.py primitives -------------------------------------------------------------------
def test_response_cache_roundtrip_and_ttl(tmp_path):
    cache = ResponseCache(tmp_path / "c", ttl_s=100)
    assert cache.get("k") is None
    cache.set("k", "body")
    assert cache.get("k") == "body"

    stale = ResponseCache(tmp_path / "c", ttl_s=-1)  # already-expired TTL
    assert stale.get("k") is None


def test_source_uses_cache_on_second_call(cache, limiter):
    company = CompanyCfg(name="Acme", ats="greenhouse", slug="acme")
    calls: list = []
    http = make_client({("GET", "/v1/boards/acme/jobs"): load("greenhouse_jobs.json")}, call_log=calls)
    source = GreenhouseSource(company, http, cache, limiter)
    source.fetch()
    source.fetch()
    assert len(calls) == 1  # second fetch served entirely from the on-disk cache


def test_source_raises_blocked_on_429(cache, limiter):
    company = CompanyCfg(name="Acme", ats="greenhouse", slug="acme")
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(429, text="slow down")))
    with pytest.raises(Blocked):
        GreenhouseSource(company, http, cache, limiter).fetch()


def test_rate_limiter_waits_between_calls():
    import time

    limiter = RateLimiter(min_interval_s=0.05)
    start = time.monotonic()
    limiter.wait("x")
    limiter.wait("x")
    assert time.monotonic() - start >= 0.05


def test_strip_html_unescapes_and_detags():
    assert strip_html("&lt;p&gt;Hello &amp; welcome&lt;/p&gt;") == "Hello & welcome"
    assert strip_html("<p>One</p><p>Two</p>") == "One\nTwo"
    assert strip_html(None) == ""


def test_dedupe_hash_ignores_case_punctuation_and_full_location():
    a = dedupe_hash("Acme Corp", "Senior Demand Planner", "Austin, TX")
    b = dedupe_hash("ACME CORP!", "senior demand planner", "Austin, Texas, United States")
    c = dedupe_hash("Acme Corp", "Junior Demand Planner", "Austin, TX")
    assert a == b
    assert a != c
