from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jobbot import filter as filt
from jobbot import salary
from jobbot.salary import base, h1b, levelsfyi

FIXTURES = Path(__file__).parent / "fixtures" / "salary"


# --- levelsfyi: title -> family mapping -----------------------------------------------------


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Senior Software Engineer", "software-engineer"),
        ("Backend Engineer", "software-engineer"),
        ("Data Engineer II", "data-engineer"),
        ("Senior Data Platform Engineer", "data-engineer"),
        ("Supply Chain Planner", "supply-chain"),
        ("Strategic Sourcing Manager", "supply-chain"),
        ("Data Analyst", "data-analyst"),
        ("Product Manager", "product-manager"),
        ("Executive Assistant", None),  # no keyword match -> no guess, not a misreport
    ],
)
def test_primary_family(title, expected):
    assert levelsfyi.primary_family(title) == expected


def test_data_engineer_falls_back_to_software_engineer_family_list():
    # spec: data-engineer tries its own slug first, software-engineer only on a 404
    assert levelsfyi._title_families("Data Engineer") == ["data-engineer", "software-engineer"]
    assert levelsfyi._title_families("Supply Chain Analyst") == ["supply-chain"]  # no fallback


# --- levelsfyi: markdown table parsing (saved fixtures) ---------------------------------------


def test_parse_levels_breakdown_table_samsara():
    md = (FIXTURES / "samsara_software-engineer.md").read_text()
    rows = levelsfyi._parse_table(md, "### Levels Breakdown")
    assert rows == [("P20", 214069), ("P30", 221060), ("P40", 357867), ("P50", 416575)]


def test_parse_levels_breakdown_table_flexport():
    md = (FIXTURES / "flexport_software-engineer.md").read_text()
    rows = levelsfyi._parse_table(md, "### Levels Breakdown")
    assert rows == [
        ("Software Engineer I", 186959),
        ("Software Engineer II", 246350),
        ("Senior Software Engineer", 325203),
        ("Staff Engineer", 401420),
        ("Senior Staff Engineer", 440000),
    ]


FLEXPORT_MD = (FIXTURES / "flexport_software-engineer.md").read_text()
SAMSARA_MD = (FIXTURES / "samsara_software-engineer.md").read_text()


def test_pick_level_ic_is_lowest():
    rows = levelsfyi._parse_table(FLEXPORT_MD, "### Levels Breakdown")
    idx, dollars = levelsfyi._pick_level(rows, "ic")
    assert (idx, dollars) == (0, 186959)


def test_pick_level_senior_ic_matches_named_level():
    rows = levelsfyi._parse_table(FLEXPORT_MD, "### Levels Breakdown")
    idx, dollars = levelsfyi._pick_level(rows, "senior_ic")
    assert (idx, dollars) == (2, 325203)  # "Senior Software Engineer"


def test_pick_level_falls_back_to_second_lowest_when_no_name_says_senior():
    rows = levelsfyi._parse_table(SAMSARA_MD, "### Levels Breakdown")
    idx, dollars = levelsfyi._pick_level(rows, "senior_ic")
    assert (idx, dollars) == (1, 221060)  # P30 - no "Senior" in any P-code level name


def test_band_uses_adjacent_real_levels():
    rows = [("A", 100), ("B", 200), ("C", 300)]
    assert levelsfyi._band(rows, 1) == (100, 300)  # interior level: real neighbours
    assert levelsfyi._band(rows, 0) == (90, 200)  # lowest level: padded floor
    assert levelsfyi._band(rows, 2) == (200, 330)  # highest level: padded ceiling


def test_provider_parse_end_to_end_flexport_senior():
    provider = levelsfyi.LevelsFyiProvider()
    md = (FIXTURES / "flexport_software-engineer.md").read_text()
    est = provider._parse(md, "senior_ic", "flexport", "software-engineer")
    assert est.kind == "total"
    assert est.source == "levels.fyi"
    assert est.url == "https://www.levels.fyi/companies/flexport/salaries/software-engineer"
    assert est.low == 246350 and est.high == 401420  # neighbours of "Senior Software Engineer"


# --- company slug candidates -----------------------------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Samsara", ["samsara"]),
        ("Loop Returns", ["loopreturns", "loop-returns"]),
        ("Flexport Inc.", ["flexport"]),
        ("Bright Machines Labs", ["brightmachines", "bright-machines"]),
        # legal forms as they appear in DOL LCA employer names
        ("MAPLEBEAR INC.", ["maplebear"]),
        ("TOAST, INC.", ["toast"]),
        ("Airbyte, Inc", ["airbyte"]),
        ("ACME L.L.C.", ["acme"]),
        ("INFOSYS LIMITED", ["infosys"]),
        ("Foo Group Inc", ["foo"]),  # suffixes are stripped repeatedly
        ("Acme Holdings, LLC", ["acme"]),
        ("Hightekers US LLP", ["hightekersus", "hightekers-us"]),
        ("Samsara Technologies Inc", ["samsaratechnologies", "samsara-technologies"]),
        ("MAPLEBEAR INC. D/B/A INSTACART", ["maplebear"]),  # legal name first, trade name dropped
        ("Acme LLC dba Acme Labs", ["acme"]),
        ("Inc", ["inc"]),  # never strip a name down to nothing
    ],
)
def test_company_slug_candidates(name, expected):
    assert base.company_slug_candidates(name) == expected


def test_company_slug_is_first_candidate():
    assert base.company_slug("Loop Returns") == "loopreturns"


# --- cache: TTL + "max 1 lookup per (company, level) per month" ------------------------------


def test_cache_round_trip(conn):
    est = base.SalaryEstimate(
        low=100_000, high=150_000, kind="total", source="levels.fyi",
        url="https://x", fetched_at=datetime.now(UTC).isoformat(),
    )  # fmt: skip
    base.store_result(conn, "acme", "software-engineer:ic", est, "levels.fyi")
    got = base.get_cached(conn, "acme", "software-engineer:ic")
    assert got is not None
    assert (got.low, got.high, got.kind) == (100_000, 150_000, "total")
    assert base.is_cache_fresh(conn, "acme", "software-engineer:ic")


def test_cache_miss_is_stored_and_still_counts_as_fresh(conn):
    """A miss (provider found nothing) still occupies the cache slot for the TTL window, so
    fill_estimates doesn't re-hit the same company/level every run."""
    base.store_result(conn, "acme", "software-engineer:ic", None, "levels.fyi")
    assert base.get_cached(conn, "acme", "software-engineer:ic") is None  # no real estimate
    assert base.is_cache_fresh(conn, "acme", "software-engineer:ic")  # but don't retry yet


def test_cache_expired_after_ttl(conn):
    stale = (datetime.now(UTC) - timedelta(days=base.CACHE_TTL_DAYS + 1)).isoformat()
    conn.execute(
        "INSERT INTO salary_estimates (company_slug, title_key, low, high, kind, source, url, fetched_at)"
        " VALUES ('acme', 'software-engineer:ic', 100000, 150000, 'total', 'levels.fyi', NULL, ?)",
        (stale,),
    )
    assert base.get_cached(conn, "acme", "software-engineer:ic") is None
    assert not base.is_cache_fresh(conn, "acme", "software-engineer:ic")


# --- H-1B LCA fallback -------------------------------------------------------------------------


def test_parse_and_store_lca_fixture(conn):
    n = h1b.parse_and_store(conn, FIXTURES / "lca_sample.xlsx")
    # 3 distinct (employer, title) keys: samsara/software engineer, samsara/senior software
    # engineer, flexport/data engineer. The retail-cashier row is dropped (irrelevant SOC).
    assert n == 3
    rows = conn.execute(
        "SELECT employer_key, job_title_key, median_base, n FROM lca_salaries ORDER BY employer_key"
    ).fetchall()
    by_key = {(r["employer_key"], r["job_title_key"]): (r["median_base"], r["n"]) for r in rows}
    assert by_key[("samsara", "software engineer")] == (160000, 3)  # median of 150k/160k/170k
    assert by_key[("samsara", "senior software engineer")] == (210000, 1)
    assert by_key[("flexport", "data engineer")] == (140000, 2)  # median of 140k and 55/hr annualised
    assert ("random-corp", "retail cashier") not in by_key  # irrelevant SOC code dropped


def test_lca_provider_exact_and_substring_match(conn):
    h1b.parse_and_store(conn, FIXTURES / "lca_sample.xlsx")
    provider = h1b.H1BLcaProvider(conn)

    exact = provider.lookup(company="Samsara Inc.", title="Software Engineer", seniority="ic")
    assert exact is not None and exact.kind == "base" and exact.source == "H-1B LCA"
    assert exact.low < 160_000 < exact.high

    substring = provider.lookup(company="Samsara Inc.", title="Software Engineer II", seniority="ic")
    assert substring is not None  # "Software Engineer II" isn't a filed title, falls back

    none = provider.lookup(company="Nonexistent Co", title="Software Engineer", seniority="ic")
    assert none is None


def test_annual_wage_units():
    assert h1b._annual_wage(150000, "Year") == 150000
    assert h1b._annual_wage(50, "Hour") == 50 * h1b.HOURS_PER_YEAR
    assert h1b._annual_wage(None, "Year") is None
    assert h1b._annual_wage(100, "Decade") is None  # unrecognised unit -> don't guess


# --- filter never sees estimates (spec item 5) -------------------------------------------------


def test_filter_module_has_no_salary_estimate_dependency():
    """Filter runs pre-scoring on a RawPosting, before any posting reaches `queued` (the only
    status fill_estimates ever touches) - so it structurally cannot see an estimate. This pins
    that down: filter.py doesn't import or reference the estimates cache at all."""
    src = inspect.getsource(filt)
    assert "salary_estimates" not in src
    assert "jobbot.salary" not in src


def test_scoring_module_has_no_salary_estimate_dependency():
    """Estimates now also exist for postings that list a salary, but they stay advisory
    (dashboard + digest only): scoring never reads them either."""
    from jobbot import score

    src = inspect.getsource(score)
    assert "salary_estimates" not in src
    assert "jobbot.salary" not in src
    assert "estimate_for" not in src


# --- fill_estimates covers every queued posting, listed salary or not -----------------------------


class FakeLevels:
    """Stands in for LevelsFyiProvider: no network. `calls` records every live lookup."""

    name = "levels.fyi"
    calls: list[tuple[str, str, str]] = []
    missing: set[str] = set()  # companies levels.fyi has nothing for

    def lookup(self, *, company, title, seniority, location=None):
        FakeLevels.calls.append((company, title, seniority))
        if company in FakeLevels.missing:
            return None
        return base.SalaryEstimate(
            low=200_000, high=300_000, kind="total", source=self.name,
            url=f"https://www.levels.fyi/companies/{base.company_slug(company)}/salaries/x",
            fetched_at=datetime.now(UTC).isoformat(),
        )  # fmt: skip


@pytest.fixture
def fake_levels(monkeypatch):
    FakeLevels.calls, FakeLevels.missing = [], set()
    monkeypatch.setattr(levelsfyi, "LevelsFyiProvider", FakeLevels)
    return FakeLevels


def _queue(conn, ext, company, title, salary=(None, None), status="queued", seniority=None):
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, salary_min,"
        " salary_max, seniority) VALUES ('x', ?, ?, ?, ?, ?, ?, ?, ?)",
        (ext, ext, status, company, title, *salary, seniority),
    )


def _seed_mixed(conn):
    _queue(
        conn, "1", "Samsara", "Senior Supply Chain Planner", (140_000, 160_000), seniority="senior_ic"
    )  # listed
    _queue(
        conn, "2", "Samsara", "Senior Supply Chain Manager", seniority="senior_ic"
    )  # same (company, level)
    _queue(conn, "3", "Flexport", "Supply Chain Planner", (100_000, 120_000))  # listed, other company
    _queue(conn, "4", "Acme", "Buyer")  # unlisted, no data
    _queue(conn, "5", "Acme", "Executive Assistant")  # no family -> skipped
    _queue(conn, "6", "Samsara", "Supply Chain Planner", status="filtered")  # not queued -> never looked up


def test_fill_estimates_looks_up_listed_salary_postings_once_per_company_level(conn, fake_levels):
    _seed_mixed(conn)
    fake_levels.missing = {"Acme"}
    stats = salary.fill_estimates(conn)
    assert [c[0] for c in fake_levels.calls] == [
        "Samsara",
        "Flexport",
        "Acme",
    ]  # listed ones included, deduped
    assert (stats.looked_up, stats.found, stats.cached_hit, stats.skipped_no_family) == (3, 2, 1, 1)
    est = salary.estimate_for(conn, 1)  # the listed-salary posting now has a cached estimate + url
    assert est is not None and est.url == "https://www.levels.fyi/companies/samsara/salaries/x"
    assert salary.estimate_for(conn, 2) == est  # shares the (company, level) row
    assert salary.estimate_for(conn, 3) is not None
    assert salary.estimate_for(conn, 4) is None and base.is_cache_fresh(
        conn, "acme", "supply-chain:ic"
    )  # miss cached


def test_fill_estimates_second_run_is_all_cache(conn, fake_levels):
    _seed_mixed(conn)
    salary.fill_estimates(conn)
    fake_levels.calls.clear()
    stats = salary.fill_estimates(conn)
    assert fake_levels.calls == [] and stats.looked_up == 0  # 30-day cache, hits and misses alike


def test_fill_estimates_limit_caps_live_lookups(conn, fake_levels):
    _seed_mixed(conn)
    stats = salary.fill_estimates(conn, limit=1)
    assert stats.looked_up == 1 and len(fake_levels.calls) == 1


def test_coverage_keeps_listed_estimated_unknown_and_counts_levels_ranges_separately(conn, fake_levels):
    _seed_mixed(conn)
    fake_levels.missing = {"Acme"}
    salary.fill_estimates(conn)
    cov = salary.coverage(conn)
    # listed: #1, #3. Unlisted: #2 has an estimate; #4 (cached miss) and #5 (no family) don't.
    assert (cov.total, cov.listed, cov.estimated, cov.unknown) == (5, 2, 1, 2)
    assert cov.levels_range == 3  # #1, #2 (Samsara) and #3 (Flexport) - listed or not
    assert cov.listed + cov.estimated + cov.unknown == cov.total


def test_pay_value_takes_the_higher_of_listed_top_and_estimate_midpoint():
    est = base.SalaryEstimate(low=180_000, high=260_000, kind="total", source="levels.fyi", fetched_at="x")
    assert salary.pay_value(None, None, None) is None
    assert salary.pay_value(150_000, None, None) == 150_000  # min only
    assert salary.pay_value(150_000, 190_000, None) == 190_000
    assert salary.pay_value(150_000, 190_000, est) == 220_000  # TC midpoint beats listed base
    assert salary.pay_value(None, 250_000, est) == 250_000
