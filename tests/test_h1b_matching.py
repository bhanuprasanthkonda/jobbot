"""H-1B LCA fallback matching (recorded filings, no network): (job family, level) per side instead
of substring matching, employer aliases, multi-file merge, retry of cached rows, measure helper."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import openpyxl
import pytest

from jobbot import db, salary
from jobbot.salary import base, h1b, h1b_measure, levelsfyi


def _lca(conn, *rows):
    """rows: (employer_key, job_title_key, median_base, n)."""
    conn.executemany(
        "INSERT INTO lca_salaries (employer_key, job_title_key, median_base, n) VALUES (?, ?, ?, ?)", rows
    )


def _queue(conn, ext, company, title, seniority="ic"):
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, seniority)"
        " VALUES ('x', ?, ?, 'queued', ?, ?, ?)",
        (ext, ext, company, title, seniority),
    )


def _cache_row(conn, slug, tkey, kind, source, low=None, high=None):
    conn.execute(
        "INSERT INTO salary_estimates (company_slug, title_key, low, high, kind, source)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (slug, tkey, low, high, kind, source),
    )


def _match(conn, company, title, seniority=None, aliases=None):
    provider = h1b.H1BLcaProvider(conn, aliases={} if aliases is None else aliases)
    return provider.match(company=company, title=title, seniority=seniority)


@pytest.fixture
def real_employers(conn):
    """The filings behind the real misses (loaded 2026-09-14), as recorded."""
    _lca(
        conn,
        ("toast", "software engineer ii", 150000, 2),
        ("toast", "principal product security engineer", 258543, 1),
        ("toast", "senior product manager", 164449, 1),
        ("airbyte", "software engineer cloud platform", 167149, 1),
        ("classdojo", "senior fullstack engineer", 225000, 1),
        ("stripe", "software engineer", 189592, 16),
        ("stripe", "backend engineer", 160805, 1),
        ("stripe", "engineer", 1, 1),  # a bare "engineer" filing: no family, must price nothing
        ("stripe", "product manager", 167024, 4),
        ("maplebear", "senior software engineer", 225000, 2),
        ("maplebear", "senior software engineer ii", 190000, 1),
        ("maplebear", "senior machine learning engineer", 215000, 10),
    )


# --- real misses ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    ["Senior Software Engineer, Toast Delivery Services", "Senior Software Engineer, Release Engineering"],
)
def test_toast_senior_swe_prices_off_its_software_engineer_filing_flagged_all_levels(
    conn, real_employers, title
):
    m = _match(conn, "Toast", title, "senior_ic")
    assert m is not None
    assert (m.family, m.level, m.median, m.n) == ("software-engineer", "senior", 150000, 2)
    assert m.all_levels and m.titles == ["software engineer ii"]  # not the PM or security filings
    est = h1b.H1BLcaProvider(conn, aliases={}).lookup(company="Toast", title=title, seniority="senior_ic")
    assert est.note == "H-1B median $150k from 2 filings (same job family, all levels)"
    assert (est.kind, est.source, est.url) == ("base", "H-1B LCA", None)
    assert est.low < 150000 < est.high


def test_airbyte_team_suffix_and_a_wrong_extractor_bucket(conn, real_employers):
    # the stored bucket can say "ic" for a title that says "Senior": the title wins
    m = _match(conn, "Airbyte", "Senior Backend Engineer, Agent Infrastructure", "ic")
    assert (m.family, m.level, m.median, m.all_levels) == ("software-engineer", "senior", 167149, True)
    assert _match(conn, "Airbyte", "Senior Site Reliability Engineer", "senior_ic").median == 167149


def test_classdojo_fullstack_and_founding_senior_match_at_the_same_level(conn, real_employers):
    m = _match(conn, "ClassDojo", "Founding Senior Software Engineer, Developer Experience", "senior_ic")
    assert (m.family, m.level, m.median, m.n, m.all_levels) == (
        "software-engineer",
        "senior",
        225000,
        1,
        False,
    )


def test_stripe_pools_only_its_own_family_and_weights_by_filings(conn, real_employers):
    m = _match(conn, "Stripe", "Backend Engineer, Core Technology", "ic")
    assert sorted(m.titles) == [
        "backend engineer",
        "software engineer",
    ]  # not product manager, not "engineer"
    assert (m.n, m.all_levels, m.median) == (17, False, 189592)  # 16 of the 17 filings are 189,592


# --- never cross families ---------------------------------------------------------------------


def test_never_crosses_families_and_a_bare_engineer_filing_prices_nothing(conn, real_employers):
    # toast's only product filing is a *senior product manager*: a software posting can't use it...
    assert "senior product manager" not in _match(conn, "Toast", "Software Engineer", "ic").titles
    # ...and a product-manager posting can't use software filings
    assert _match(conn, "Airbyte", "Product Manager", "ic") is None
    assert _match(conn, "ClassDojo", "Senior Product Manager, Growth", "senior_ic") is None
    # a filed title like "engineer" has no family, so it can't price any posting, however generic
    assert _match(conn, "Stripe", "Engineer", "ic") is None
    assert "engineer" not in _match(conn, "Stripe", "Software Engineer", "ic").titles
    assert _match(conn, "Stripe", "Executive Assistant", "ic") is None  # unrecognised posting title


def test_product_manager_is_not_a_people_manager_and_people_managers_get_no_ic_fallback(conn, real_employers):
    pm = _match(conn, "Stripe", "Product Manager, Billing", "manager")
    assert (pm.family, pm.level, pm.all_levels) == ("product-manager", "ic", False)
    # an engineering *manager* never prices off individual-contributor filings...
    assert _match(conn, "Toast", "Senior Manager, Software Engineering - Toast IQ", "senior_manager") is None
    # ...and an IC posting never prices off a manager's filing
    _lca(conn, ("acme", "software engineering manager", 250000, 3))
    assert _match(conn, "Acme", "Software Engineer", "ic") is None
    assert _match(conn, "Acme", "Engineering Manager, Software Engineering", "manager").median == 250000


# --- employers: aliases and legal-form suffixes -----------------------------------------------


def test_alias_maps_the_job_board_name_to_the_legal_filer(conn, real_employers):
    title = "Senior Software Engineer II, AI Labs"
    assert _match(conn, "Instacart", title, "senior_ic") is None  # filed as MAPLEBEAR INC.
    m = _match(conn, "Instacart", title, "senior_ic", {"instacart": ["maplebear"]})
    assert (m.median, m.n, m.all_levels) == (225000, 3, False)  # 2 + 1 filings
    assert "senior machine learning engineer" not in m.titles  # no family -> never pooled


def test_shipped_alias_file_loads():
    aliases = h1b.load_aliases()
    assert aliases["instacart"] == ["maplebear"]
    assert aliases["robinhood"] == ["robinhoodmarkets"]


def test_load_aliases_slugs_both_sides_and_accepts_lists(tmp_path):
    f = tmp_path / "a.yaml"
    f.write_text('Instacart: Maplebear Inc.\nMeta Platforms: ["Meta Platforms, Inc.", Facebook Inc]\n')
    assert h1b.load_aliases(f) == {"instacart": ["maplebear"], "metaplatforms": ["metaplatforms", "facebook"]}
    assert h1b.load_aliases(tmp_path / "missing.yaml") == {}


def test_employer_keys_try_generic_tails_both_ways():
    assert h1b.employer_keys("Samsara Inc.")[:2] == ["samsara", "samsaratechnologies"]
    assert "cisco" in h1b.employer_keys("Cisco Systems")  # strips a long tail
    assert "camp" not in h1b.employer_keys("Campus")  # but never the short ones ("us")
    assert h1b.employer_keys("Instacart", {"instacart": ["maplebear"]})[-1] == "maplebear"
    assert h1b.employer_keys("") == []


def test_employer_filed_with_a_technologies_suffix_still_meets_the_posting_company(conn):
    _lca(conn, ("samsaratechnologies", "software engineer", 160000, 3))
    assert _match(conn, "Samsara", "Software Engineer", "ic").median == 160000


# --- title helpers ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Senior Software Engineer, Toast Delivery Services", "Senior Software Engineer"),
        ("Software Engineer - Payments", "Software Engineer"),
        ("Software Engineer, Backend | Product Engineering - SF Only", "Software Engineer"),
        ("Backend Engineer (Remote)", "Backend Engineer"),
        ("Full-Stack Engineer", "Full-Stack Engineer"),  # a hyphen inside a word isn't a suffix
    ],
)
def test_strip_title_suffix(title, expected):
    assert h1b.strip_title_suffix(title) == expected


@pytest.mark.parametrize(
    "title,seniority,expected",
    [
        ("Software Engineer", None, "ic"),
        ("Software Engineer II", "senior_ic", "ic"),  # an explicit II beats a loose extractor bucket
        ("Software Engineer III", "ic", "senior"),
        ("senior software engineer", None, "senior"),
        ("Sr. Software Engineer", "ic", "senior"),
        ("Software Engineer, Lead Generation", None, "ic"),  # "lead" after the comma is a team name
        ("Engineering Manager", None, "mgmt"),
        ("Software Engineer", "senior_ic", "senior"),  # an unmarked title defers to the stored bucket
    ],
)
def test_title_level(title, seniority, expected):
    assert h1b.title_level(title, seniority) == expected


def test_title_family_prefers_the_head_and_falls_back_to_the_whole_title():
    assert h1b.title_family("Manager, Supply Chain Planning") == "supply-chain"
    assert h1b.title_family("Product Manager, Software Platform") == "product-manager"
    assert h1b.title_family("Fullstack Engineer") == "software-engineer"
    assert h1b.title_family("Engineer") is None


# --- multi-file merge -------------------------------------------------------------------------


def _xlsx(path: Path, rows) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(
        ["CASE_NUMBER", "EMPLOYER_NAME", "JOB_TITLE", "SOC_CODE", "WAGE_RATE_OF_PAY_FROM", "WAGE_UNIT_OF_PAY"]
    )
    for r in rows:
        ws.append(list(r))
    wb.save(path)
    return path


def _soft(case, wage, employer="ACME INC."):
    return (case, employer, "Software Engineer", "15-1252", wage, "Year")


def _acme(conn):
    r = conn.execute("SELECT median_base, n FROM lca_salaries WHERE employer_key = 'acme'").fetchone()
    return r["median_base"], r["n"]


def test_parse_and_store_pools_filings_across_files_not_a_median_of_medians(conn, tmp_path):
    a = _xlsx(tmp_path / "a.xlsx", [_soft("A1", 100_000), _soft("A2", 110_000), _soft("A3", 120_000)])
    b = _xlsx(tmp_path / "b.xlsx", [_soft("B1", 200_000)])
    assert h1b.parse_and_store(conn, [a, b]) == 1
    assert _acme(conn) == (120_000, 4)  # pooled [100,110,120,200]; the per-file medians were 110k and 200k


def test_parse_and_store_counts_a_case_once_when_cumulative_files_overlap(conn, tmp_path):
    first = [_soft("C1", 100_000), _soft("C2", 110_000), _soft("C3", 120_000)]
    q3 = _xlsx(tmp_path / "q3.xlsx", first)
    q4 = _xlsx(tmp_path / "q4.xlsx", [*first, _soft("C4", 130_000)])  # the Q4 file contains Q3's cases
    h1b.parse_and_store(conn, [q3, q4])
    assert _acme(conn) == (120_000, 4)  # not 7 filings


def test_parse_and_store_rebuilds_from_exactly_the_files_given_and_a_bad_file_changes_nothing(conn, tmp_path):
    h1b.parse_and_store(conn, _xlsx(tmp_path / "old.xlsx", [_soft("O1", 90_000, employer="OLD CO")]))
    bad = tmp_path / "bad.xlsx"
    wb = openpyxl.Workbook()
    wb.active.append(["NOT", "THE", "RIGHT", "COLUMNS"])
    wb.save(bad)
    with pytest.raises(ValueError, match="bad.xlsx"):
        h1b.parse_and_store(conn, [bad])
    assert [r[0] for r in conn.execute("SELECT employer_key FROM lca_salaries")] == ["old"]  # untouched
    h1b.parse_and_store(conn, _xlsx(tmp_path / "new.xlsx", [_soft("N1", 95_000, employer="NEW LLC")]))
    assert [r[0] for r in conn.execute("SELECT employer_key FROM lca_salaries")] == ["new"]


def test_a_single_path_still_works(conn, tmp_path):
    assert h1b.parse_and_store(conn, _xlsx(tmp_path / "one.xlsx", [_soft("S1", 100_000)])) == 1


def test_weighted_median_matches_the_expanded_list_median():
    assert h1b._weighted_median([(160, 3)]) == 160
    assert h1b._weighted_median([(100, 1), (200, 1)]) == 200  # upper median, like parse_and_store
    assert h1b._weighted_median([(100, 3), (300, 1)]) == 100
    assert h1b._weighted_median([(300, 2), (100, 1), (200, 1)]) == 300  # [100,200,300,300] -> index 2


# --- note: stored, returned, shown ------------------------------------------------------------


def test_note_round_trips_through_the_cache(conn):
    est = base.SalaryEstimate(
        low=1, high=2, kind="base", source="H-1B LCA", fetched_at=datetime.now(UTC).isoformat(), note="n=3"
    )
    base.store_result(conn, "acme", "software-engineer:ic", est, "H-1B LCA")
    assert base.get_cached(conn, "acme", "software-engineer:ic").note == "n=3"
    base.store_result(conn, "acme", "software-engineer:ic", None, "H-1B LCA")  # a later miss clears it
    assert base.get_cached(conn, "acme", "software-engineer:ic") is None


# --- retry cached H-1B rows after a matcher / data change -------------------------------------


def test_retry_h1b_reprices_cached_h1b_rows_without_touching_levels_or_the_network(
    conn, real_employers, monkeypatch
):
    def boom(*a, **k):
        raise AssertionError("retry must not construct or call the levels.fyi provider")

    monkeypatch.setattr(levelsfyi, "LevelsFyiProvider", boom)
    senior = "software-engineer:senior_ic"
    _queue(conn, "1", "Toast", "Senior Software Engineer, Toast Delivery Services", "senior_ic")
    _queue(conn, "2", "Toast", "Senior Software Engineer, Release Engineering", "senior_ic")
    _queue(conn, "3", "ClassDojo", "Founding Senior Software Engineer, DX", "senior_ic")
    _queue(conn, "4", "Samsara", "Senior Software Engineer", "senior_ic")  # a levels.fyi row
    _queue(conn, "5", "Nobody", "Senior Software Engineer", "senior_ic")  # stays a miss
    _queue(conn, "6", "Acme", "Senior Software Engineer", "senior_ic")  # a hit the old matcher got wrong
    _cache_row(conn, "toast", senior, "none", "H-1B LCA")
    _cache_row(conn, "classdojo", senior, "none", "H-1B LCA")
    _cache_row(conn, "samsara", senior, "total", "levels.fyi", 200_000, 300_000)
    _cache_row(conn, "nobody", senior, "none", "H-1B LCA")
    _cache_row(conn, "acme", senior, "base", "H-1B LCA", 1, 2)
    _lca(conn, ("acme", "engineer", 1, 1))  # what the substring rule matched; it has no family

    stats = salary.retry_h1b(conn, h1b.H1BLcaProvider(conn, aliases={}))

    assert (stats.looked_up, stats.found) == (4, 2)  # toast, classdojo, nobody, acme -> 2 priced
    toast = salary.estimate_for(conn, 1)
    assert salary.estimate_for(conn, 2) == toast  # one (company, level) row serves both postings
    assert toast.source == "H-1B LCA" and "all levels" in toast.note
    assert salary.estimate_for(conn, 3).low == 202_500
    assert salary.estimate_for(conn, 4).source == "levels.fyi"  # untouched
    assert salary.estimate_for(conn, 5) is None
    assert salary.estimate_for(conn, 6) is None  # the old hit became a cached miss
    assert base.is_cache_fresh(conn, "acme", senior)


# --- the read-only measure helper -------------------------------------------------------------


def test_measure_reports_before_and_after_and_opens_the_db_read_only(tmp_path):
    path = tmp_path / "m.db"
    conn = db.connect(path)
    db.migrate(conn)
    _queue(conn, "1", "Toast", "Senior Software Engineer, Toast Delivery Services", "senior_ic")
    _queue(conn, "2", "Stripe", "Senior Software Engineer", "senior_ic")  # levels.fyi has this one
    _queue(conn, "3", "Nobody", "Senior Software Engineer", "senior_ic")
    _lca(conn, ("toast", "software engineer ii", 150000, 2))
    _cache_row(conn, "stripe", "software-engineer:senior_ic", "total", "levels.fyi", 1, 2)
    conn.close()

    ro = h1b_measure.open_readonly(str(path))
    report = h1b_measure.measure(ro)
    assert "misses (no levels.fyi estimate): 2 groups (2 postings)" in report
    assert "before (substring matcher): 0 groups" in report  # neither title contains the other
    assert "after  (family + level)   : 1 groups / 1 postings" in report
    assert "Toast |" in report and "all levels" in report and "median $150,000, n=2" in report
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("DELETE FROM lca_salaries")


# --- CLI ----------------------------------------------------------------------------------------


@pytest.fixture
def cli(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from jobbot.config import Profile
    from jobbot.salary import cli as salary_cli

    prof = Profile(name="t", dir=tmp_path / "profiles" / "t")
    monkeypatch.setattr(salary_cli, "_profile", lambda ctx: prof)
    runner = CliRunner()
    return lambda *args: runner.invoke(salary_cli.salary_app, list(args)), prof


def test_cli_update_lca_takes_several_local_files_and_pools_them(cli, tmp_path):
    invoke, prof = cli
    a = _xlsx(tmp_path / "a.xlsx", [_soft("A1", 100_000), _soft("A2", 110_000)])
    b = _xlsx(tmp_path / "b.xlsx", [_soft("A2", 110_000), _soft("B1", 300_000)])  # A2 is in both files
    res = invoke("update-lca", "--file", str(a), "--file", str(b))
    assert res.exit_code == 0, res.output
    assert "stored 1 (employer, title) medians from 2 file(s)" in res.output
    conn = db.connect(prof.db_path)
    r = conn.execute("SELECT median_base, n FROM lca_salaries").fetchone()
    assert (r["median_base"], r["n"]) == (110_000, 3)  # pooled [100k, 110k, 300k], A2 counted once


def test_cli_backfill_retry_misses_h1b_and_rejects_other_values(cli):
    invoke, prof = cli
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    _queue(conn, "1", "Toast", "Senior Software Engineer, Release Engineering", "senior_ic")
    _lca(conn, ("toast", "software engineer ii", 150000, 2))
    _cache_row(conn, "toast", "software-engineer:senior_ic", "none", "H-1B LCA")
    conn.close()
    res = invoke("backfill", "--retry-misses", "h1b")
    assert res.exit_code == 0, res.output
    assert "h1b retried=1 now_found=1" in res.output
    assert invoke("backfill", "--retry-misses", "levels").exit_code != 0
