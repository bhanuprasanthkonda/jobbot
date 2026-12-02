"""S8 company-first discovery: slug guesses, careers-page ATS detection (fixture HTML), resolver
ordering + budget against a fake transport, round-robin selection, source switches."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from jobbot import companies
from jobbot.companies import seeds
from jobbot.config import (
    DEFAULT_SOURCES,
    CriteriaConfig,
    Settings,
    SourcesConfig,
    effective_sources,
    set_source_switch,
)
from jobbot.discover import pipeline

FIXTURES = Path(__file__).parent / "fixtures"


# --- slugs ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "website", "expected"),
    [
        ("Acme", None, ["acme"]),
        ("Acme Technologies, Inc.", None, ["acme", "acmetechnologiesinc"]),
        ("Bright Machines", None, ["brightmachines", "bright-machines"]),
        ("GOOGLE LLC", None, ["google", "googlellc"]),
        ("Loop Returns", "https://www.loopreturns.com/", ["loopreturns", "loop-returns"]),
        ("Acme Labs", "https://acme.co.uk", ["acme", "acmelabs"]),
        ("project44", None, ["project44"]),
    ],
)
def test_slug_candidates(name, website, expected):
    assert companies.slug_candidates(name, website) == expected


def test_slug_candidates_capped_per_ats():
    guesses = companies.slug_candidates("Some Long Company Name Holdings", "https://slcn.io")
    assert guesses[: companies.MAX_SLUGS_PER_ATS] == ["slcn", "somelongcompanyname", "some-long-company-name"]


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("AMAZON.COM SERVICES LLC", "Amazon.com Services"),
        ("GOOGLE LLC", "Google"),
        ("MICROSOFT CORPORATION", "Microsoft"),
        ("IBM CORP", "IBM"),
        ("Stripe, Inc.", "Stripe"),
        ("TATA CONSULTANCY SERVICES LIMITED", "Tata Consultancy Services"),
    ],
)
def test_clean_name(raw, clean):
    assert seeds.clean_name(raw) == clean


# --- careers page ----------------------------------------------------------------------


def test_find_ats_links_from_fixture_html():
    html = (FIXTURES / "careers_page.html").read_text()
    links = companies.find_ats_links(html)
    # ATS priority order, embed `for=` slug and plain board link collapse to one entry,
    # escaped JSON slashes are handled, en-US locale segment is skipped for Workday,
    # www.bamboohr.com (the vendor's own site) is not a slug
    assert links == [
        ("greenhouse", "acmecorp"),
        ("lever", "acme-legacy"),
        ("workday", "acme.wd5/AcmeCareers"),
    ]


def test_find_ats_links_redirect_target_url():
    assert companies.find_ats_links("https://jobs.ashbyhq.com/notion") == [("ashby", "notion")]
    assert companies.find_ats_links("https://acme.com/careers") == []


def test_workday_slug_roundtrip():
    slug = companies.workday_slug("nvidia", "wd5", "NVIDIAExternalCareerSite")
    assert companies.parse_workday_slug(slug) == ("nvidia", "wd5", "NVIDIAExternalCareerSite")
    assert companies.parse_workday_slug("just-a-slug") is None


# --- resolver ----------------------------------------------------------------------------


class FakeTransport(companies.Transport):
    """Scripted answers keyed by (method, host, path); records the order of requests."""

    def __init__(self, routes: dict[tuple[str, str, str], httpx.Response]):
        self.routes = routes
        self.calls: list[tuple[str, str]] = []
        self.requests = 0

    def request(self, method: str, url: str, **kwargs):
        u = httpx.URL(url)
        self.calls.append((method, u.host + u.path))
        self.requests += 1
        resp = self.routes.get((method, u.host, u.path))
        if resp is None:
            return httpx.Response(404, text="Not Found", request=httpx.Request(method, url))
        resp._request = httpx.Request(method, url)
        return resp


def _ok(json=None, text=None, url=None, headers=None):
    r = httpx.Response(200, json=json, text=text, headers=headers)
    if url:
        r._request = httpx.Request("GET", url)
    return r


def test_resolve_prefers_careers_page_over_probes():
    html = (FIXTURES / "careers_page.html").read_text()
    t = FakeTransport(
        {
            ("GET", "acme.com", "/careers"): _ok(text=html),
            ("GET", "boards-api.greenhouse.io", "/v1/boards/acmecorp/jobs"): _ok(json={"jobs": []}),
        }
    )
    res = companies.resolve("Acme Corp", "https://acme.com", t)
    assert (res.ats_type, res.ats_slug, res.via) == ("greenhouse", "acmecorp", "careers_page")
    assert res.domain == "acme.com"
    assert t.requests == 2  # careers page + one verifying probe, no slug guessing


def test_resolve_falls_through_when_careers_page_slug_is_stale():
    # careers page links jobs.lever.co/rescale but the API 404s it; the name probe on Ashby hits
    t = FakeTransport(
        {
            ("GET", "rescale.com", "/careers"): _ok(text='<a href="https://jobs.lever.co/rescale">Jobs</a>'),
            ("GET", "api.ashbyhq.com", "/posting-api/job-board/rescale"): _ok(json={"jobs": []}),
        }
    )
    res = companies.resolve("Rescale", "https://rescale.com", t)
    assert (res.ats_type, res.ats_slug, res.via) == ("ashby", "rescale", "probe:ashby")


def test_resolve_probe_order_and_budget():
    # careers/jobs pages 404, Greenhouse misses all 3 slugs, Lever hits the 2nd
    t = FakeTransport({("GET", "api.lever.co", "/v0/postings/bright-machines"): _ok(json=[])})
    res = companies.resolve("Bright Machines Inc", None, t)
    assert (res.ats_type, res.ats_slug, res.via) == ("lever", "bright-machines", "probe:lever")
    hosts = [h for _, h in t.calls]
    assert hosts[:3] == [
        "boards-api.greenhouse.io/v1/boards/brightmachines/jobs",
        "boards-api.greenhouse.io/v1/boards/bright-machines/jobs",
        "boards-api.greenhouse.io/v1/boards/brightmachinesinc/jobs",
    ]
    assert hosts[3:5] == [
        "api.lever.co/v0/postings/brightmachines",
        "api.lever.co/v0/postings/bright-machines",
    ]
    assert len(hosts) == 5


def test_resolve_miss_records_unknown_and_never_guesses_workday(conn):
    t = FakeTransport({})
    res = companies.resolve("Nobody Corp", None, t)
    assert res.ats_type == "unknown" and res.via == "none"
    assert not any("myworkdayjobs" in h for _, h in t.calls)
    # 6 probe-able ATSs x at most MAX_SLUGS_PER_ATS guesses ("nobody" + "nobodycorp" = 2 here)
    assert t.requests == 6 * 2
    companies.record(conn, "Nobody Corp", res, "h1b")
    row = conn.execute("SELECT * FROM companies WHERE name = 'Nobody Corp'").fetchone()
    assert row["ats_type"] == "unknown" and row["retry_after"] > row["resolved_at"]


def test_smartrecruiters_workable_and_bamboohr_hit_conditions():
    assert companies.probe_hit("smartrecruiters", "x", _ok(json={"totalFound": 0})) is False
    assert companies.probe_hit("smartrecruiters", "x", _ok(json={"totalFound": 3})) is True
    assert companies.probe_hit("workable", "x", _ok(json={"total": 0, "results": []})) is False
    assert companies.probe_hit("workable", "x", _ok(json={"total": 2, "results": [{}, {}]})) is True
    assert companies.probe_hit("greenhouse", "x", _ok(json={"jobs": []})) is True
    marketing = _ok(text="<html>", url="https://www.bamboohr.com", headers={"content-type": "text/html"})
    assert companies.probe_hit("bamboohr", "acme", marketing) is False
    real = _ok(json={"result": []}, url="https://acme.bamboohr.com/careers/list")
    assert companies.probe_hit("bamboohr", "acme", real) is True


def test_transport_backs_off_on_429_then_gives_up():
    attempts = []

    def handler(request):
        attempts.append(request.url.path)
        return httpx.Response(429)

    slept = []
    t = companies.Transport(httpx.Client(transport=httpx.MockTransport(handler)), sleep=slept.append)
    t.limiter.min_interval_s = 0
    assert t.request("GET", "https://api.lever.co/v0/postings/x") is None
    assert len(attempts) == 3 and slept == [2, 4, 8]


# --- seeds + pending + round robin -----------------------------------------------------


def test_h1b_employers_honours_soc_prefixes_from_criteria():
    xlsx = FIXTURES / "salary" / "lca_sample.xlsx"
    # fixture has Samsara Inc./Flexport Inc. under software SOC 15-1xxx and Random Corp under
    # 41-2011 (retail sales) - a non-software prefix list should keep only the latter
    # ("Corp" is a legal-suffix clean_name strips).
    assert seeds.h1b_employers(xlsx, soc_prefixes=["41-201"]) == {"Random": 1}
    assert "Random" not in seeds.h1b_employers(xlsx, soc_prefixes=["15-1"])


def test_pending_seeds_orders_by_source_then_rank_and_skips_resolved(conn):
    seeds._upsert(conn, "Big Filer", None, "h1b", 900)
    seeds._upsert(conn, "Small Filer", None, "h1b", 5)
    seeds._upsert(conn, "YC Startup", "https://yc.example.com", "yc", 40)
    seeds._upsert(conn, "Hand Added", None, "manual", 1_000_000)
    seeds._upsert(conn, "Big Filer", None, "yc", 10)  # same company from two sources -> once
    companies.record(conn, "Small Filer", companies.Resolution("lever", "small", None, "probe:lever"), "h1b")
    pending = companies.pending_seeds(conn, limit=None, source=None, blocklist=["hand added"])
    assert [r["name"] for r in pending] == ["YC Startup", "Big Filer"]
    only_h1b = companies.pending_seeds(conn, limit=1, source="h1b", blocklist=[])
    assert [r["name"] for r in only_h1b] == ["Big Filer"]


def test_pending_seeds_retries_unknown_after_30_days(conn):
    seeds._upsert(conn, "Maybe Later", None, "h1b", 1)
    companies.record(conn, "Maybe Later", companies.Resolution("unknown", None, None, "none"), "h1b")
    assert companies.pending_seeds(conn, limit=None, source=None, blocklist=[]) == []
    conn.execute("UPDATE companies SET retry_after = datetime('now', '-1 day') WHERE name = 'Maybe Later'")
    pending = companies.pending_seeds(conn, limit=None, source=None, blocklist=[])
    assert [r["name"] for r in pending] == ["Maybe Later"]


def test_pick_round_robin_never_fetched_first_then_oldest(conn):
    for name, ats, slug, fetched in [
        ("A", "greenhouse", "a", "2026-01-03 00:00:00"),
        ("B", "lever", "b", None),
        ("C", "ashby", "c", "2026-01-01 00:00:00"),
        ("D", "unknown", None, None),
        ("E", "workday", "e.wd1/Ext", "2026-01-02 00:00:00"),
    ]:
        conn.execute(
            "INSERT INTO companies (name, ats_type, ats_slug, last_fetched_at) VALUES (?, ?, ?, ?)",
            (name, ats, slug, fetched),
        )
    conn.execute("UPDATE companies SET blocked = 1 WHERE name = 'C'")
    assert [r["name"] for r in companies.pick_round_robin(conn, 2)] == ["B", "E"]
    companies.mark_fetched(conn, "B")
    companies.mark_fetched(conn, "E")
    assert [r["name"] for r in companies.pick_round_robin(conn, 2)] == ["A", "B"]
    # a switched-off ATS drops out of the rotation
    assert [r["name"] for r in companies.pick_round_robin(conn, 5, {"workday": False})] == ["A", "B"]


def test_select_companies_merges_overrides_and_db_rows(conn):
    conn.executemany(
        "INSERT INTO companies (name, ats_type, ats_slug) VALUES (?, ?, ?)",
        [
            ("Db Co", "greenhouse", "dbco"),
            ("Blocked Co", "lever", "blocked"),
            ("Wd Co", "workday", "wd.wd5/Site"),
            ("Bad Wd", "workday", "noslug"),
        ],
    )
    cfg = SourcesConfig.model_validate(
        {"companies": [{"name": "Pinned", "ats": "ashby", "slug": "pinned"}], "blocklist": ["blocked co"]}
    )
    picked = pipeline.select_companies(conn, cfg, max_companies=10, enabled=None)
    by_name = {c.name: c for c in picked}
    assert set(by_name) == {"Pinned", "Db Co", "Wd Co"}
    assert (by_name["Wd Co"].tenant, by_name["Wd Co"].wd, by_name["Wd Co"].site) == ("wd", "wd5", "Site")
    assert pipeline.company_slug(by_name["Wd Co"]) == "wd.wd5/Site"


def test_from_manual_and_from_postings(conn, tmp_path):
    manual = tmp_path / "companies_manual.yaml"
    manual.write_text("companies:\n- Plain Name\n- {name: With Site, website: https://withsite.io}\n")
    assert seeds.from_manual(conn, manual) == 2
    conn.execute(
        "INSERT INTO postings (source, external_id, company, title, apply_url) VALUES"
        " ('adzuna', '1', 'Acme', 'x', 'https://jobs.lever.co/acme/123'),"
        " ('adzuna', '2', 'Beta', 'x', 'https://careers.beta.com/apply/9'),"
        " ('jsearch', '3', 'Gamma', 'x', 'https://www.linkedin.com/jobs/view/1')"
    )
    assert seeds.from_postings(conn) == 2
    rows = {r["name"]: r for r in conn.execute("SELECT * FROM company_seeds")}
    assert rows["With Site"]["website"] == "https://withsite.io"
    assert rows["With Site"]["hint_source"] == "manual"
    assert rows["Beta"]["website"] == "careers.beta.com"
    acme = conn.execute("SELECT ats_type, ats_slug FROM companies WHERE name = 'Acme'").fetchone()
    assert tuple(acme) == ("lever", "acme")  # ATS-hosted apply_url resolves without probing


def test_from_yc_filters_us_active_hiring(conn, tmp_path):
    us = ["United States of America"]
    data = [
        {"name": "US Hiring", "website": "https://a.com", "status": "Active", "regions": us, "team_size": 3,
         "isHiring": True},
        {"name": "US Big", "website": "https://b.com", "status": "Public", "regions": us, "team_size": 500},
        {"name": "US Tiny", "website": None, "status": "Active", "regions": us, "team_size": 2},
        {"name": "UK", "website": "https://c.com", "status": "Active", "regions": ["Europe"],
         "team_size": 50},
        {"name": "Dead", "website": None, "status": "Inactive", "regions": us, "team_size": 50},
    ]  # fmt: skip
    (tmp_path / "yc_companies.json").write_text(__import__("json").dumps(data))
    n = seeds.from_yc(conn, tmp_path, http=None)  # cache hit -> no request
    assert n == 2
    got = {r[0] for r in conn.execute("SELECT name FROM company_seeds WHERE hint_source='yc'")}
    assert got == {"US Hiring", "US Big"}


# --- switches ------------------------------------------------------------------------------


def test_set_source_switch_edits_one_line_and_keeps_comments(tmp_path):
    p = tmp_path / "settings.yaml"
    p.write_text('vault_path: "/v"\n# keep me\nsources: {linkedin: false, indeed: false}\nport: 1\n')
    out = set_source_switch("linkedin", True, p)
    assert out["linkedin"] is True and out["greenhouse"] is True
    text = p.read_text()
    assert "# keep me" in text and "port: 1" in text and text.count("sources:") == 1
    assert Settings.model_validate(__import__("yaml").safe_load(text)).sources["linkedin"] is True
    with pytest.raises(KeyError):
        set_source_switch("myspace", True, p)


def test_set_source_switch_appends_when_missing(tmp_path):
    p = tmp_path / "settings.yaml"
    p.write_text('vault_path: "/v"\n')
    set_source_switch("indeed", True, p)
    assert __import__("yaml").safe_load(p.read_text())["sources"]["indeed"] is True


def test_effective_sources_profile_override():
    s = Settings(vault_path="/v", sources={"linkedin": False})
    c = CriteriaConfig(sources={"linkedin": True, "adzuna": False})
    eff = effective_sources(s, c)
    assert eff["linkedin"] is True and eff["adzuna"] is False and eff["greenhouse"] is True
    assert set(eff) == set(DEFAULT_SOURCES)


def test_run_discovery_logs_disabled_sources_and_skips_them(conn, monkeypatch, tmp_path):
    calls = []

    def factory(timeout: float = 20.0):
        def handler(request):
            calls.append(request.url.host)
            return httpx.Response(200, json={"jobs": []})

        return httpx.Client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(pipeline, "build_http_client", factory)
    cfg = SourcesConfig.model_validate(
        {
            "companies": [
                {"name": "Gh", "ats": "greenhouse", "slug": "gh"},
                {"name": "Lv", "ats": "lever", "slug": "lv"},
            ],
            "browser_sources": {"linkedin": {"enabled": True}},
        }
    )
    enabled = dict(DEFAULT_SOURCES) | {"lever": False}
    stats = pipeline.run_discovery(
        conn,
        criteria=CriteriaConfig(functions=["backend"]),
        sources_cfg=cfg,
        env={},
        cache_dir=tmp_path / "cache",
        browser_data_dir=tmp_path,
        enabled=enabled,
    )
    assert calls == ["boards-api.greenhouse.io"]  # lever skipped, linkedin never launched
    assert "linkedin: disabled" in stats.errors and "indeed: disabled" in stats.errors
    assert "lever: disabled" in stats.errors


def test_age_out_scoped_to_companies_fetched_this_run(conn):
    conn.execute(
        "INSERT INTO postings (source, external_id, company, title, status) VALUES"
        " ('greenhouse', 'a1', 'A', 'x', 'queued'), ('greenhouse', 'b1', 'B', 'x', 'queued')"
    )
    # only A was this run's turn and it no longer lists a1; B wasn't fetched at all
    pipeline._age_out_missing(conn, {"greenhouse": set()}, {"greenhouse": {"A"}})
    missed = dict(conn.execute("SELECT company, missed_runs FROM postings").fetchall())
    assert missed == {"A": 1, "B": 0}
