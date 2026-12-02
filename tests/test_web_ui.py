"""S9 UI: theme/density hooks render, static assets are served, view-shaping helpers, and the
design tokens pass WCAG AA (jobbot.web.contrast)."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobbot import db
from jobbot.config import Profile, Settings, load_criteria_config
from jobbot.salary import _cache_key, base
from jobbot.web import contrast
from jobbot.web.app import STATIC_DIR, _filter_chips, _fit_class, _next_run_label, _salary_chip, create_app

CSS = (STATIC_DIR / "app.css").read_text()


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    d = tmp_path / "profiles" / "example"
    d.mkdir(parents=True)
    (d / "criteria.yaml").write_text("functions: []\nsalary_floor: 150000\n")
    conn = db.connect(Profile(name="example", dir=d).db_path)
    db.migrate(conn)
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, location,"
        " remote, near_home, salary_min, salary_max, apply_url, description, posted_at)"
        " VALUES ('greenhouse','1','h1','queued','Samsara','Supply Chain Planner','Remote',"
        "1,1,120000,140000,'https://x.example/1','Desc.', '2026-09-11')"
    )
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, location,"
        " remote, near_home)"
        " VALUES ('lever','2','h2','queued','NoSalary Co','Buyer','Austin, TX (Hybrid)',0,0)"
    )
    conn.execute(
        "INSERT INTO scores (posting_id, model, prompt_version, fit, reasons, gaps, red_flags)"
        " VALUES (1,'qwen',3,92,'[\"planning match\"]','[\"no SAP\"]','[]')"
    )
    conn.commit()
    conn.close()
    app = create_app(Settings(vault_path=tmp_path / "vault"), profiles_dir=tmp_path / "profiles")
    return TestClient(app)


# --- rendering hooks ----------------------------------------------------------------------


def test_theme_and_density_hooks_render(client: TestClient):
    html = client.get("/p/example/queue").text
    assert 'id="theme-toggle"' in html
    assert "localStorage.getItem('jobbot.theme')" in html  # pre-paint theme resolution
    assert 'data-density-set="comfortable"' in html and 'data-density-set="compact"' in html
    assert 'data-page="queue"' in html
    assert 'aria-current="page"' in html  # active nav tab


def test_css_defines_both_themes_and_density():
    assert ":root {" in CSS and ':root[data-theme="dark"] {' in CSS
    assert '[data-density="compact"] .card' in CSS
    assert "@import" not in CSS and "fonts.googleapis" not in CSS  # system stack only


def test_static_assets_served(client: TestClient):
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_card_shows_pill_badges_salary_and_age(client: TestClient):
    html = client.get("/p/example/queue").text
    assert 'class="fit fit-strong"' in html  # 92 -> strong step
    assert "⭐ Near home" in html and ">Remote<" in html and ">Hybrid<" in html
    assert "$120k–$140k" in html and "⚠ below floor" in html  # listed salary under the 150k floor
    assert "salary ?" in html  # missing salary edge state
    assert ">3d<" in html or ">?<" in html  # age from posted_at (3d as of 2026-09-14), "?" when unknown
    assert 'class="fit fit-none"' in html  # unscored posting -> outline pill


def test_empty_queue_names_next_run(client: TestClient):
    html = client.get("/p/example/queue?q=zzzz").text
    assert "No results for these filters" in html
    assert "Clear filters" in html and "“zzzz”" in html  # active-filter chip


def test_stats_charts_have_titles_and_axes(client: TestClient):
    html = client.get("/p/example/stats").text
    assert "Fit score histogram" in html and "fit score (bucket start)" in html
    assert 'role="img"' in html


# --- view helpers -------------------------------------------------------------------------


def test_fit_class_steps():
    got = [_fit_class(f) for f in (95, 90, 89, 75, 74, 60, 59, None)]
    assert got == ["fit-strong"] * 2 + ["fit-medium"] * 2 + ["fit-light"] * 2 + ["fit-none"] * 2


def test_next_run_label():
    assert _next_run_label(datetime(2026, 9, 14, 13, 5)) == "16:00"
    assert _next_run_label(datetime(2026, 9, 14, 22, 30)) == "tomorrow 09:00"


def test_filter_chips_drop_one_filter_each():
    filters = {"location": "remote", "near_home": True, "source": "", "min_fit": 80, "q": ""}
    chips = _filter_chips(filters, "/q")
    assert [c[0] for c in chips] == ["location: remote", "⭐ near home", "fit ≥ 80"]
    assert chips[0][1] == "/q?near_home=1&min_fit=80"
    assert chips[2][1] == "/q?location=remote&near_home=1"


def test_salary_chip_listed_vs_missing():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT 1 id, 100000 salary_min, 100000 salary_max").fetchone()
    assert _salary_chip(row, None, 120000) == {
        "label": "$100k",
        "est": None,
        "pay": 100000,
        "below_floor": True,
    }
    row = conn.execute("SELECT 1 id, NULL salary_min, NULL salary_max").fetchone()
    assert _salary_chip(row, None, 0)["label"] == ""


def _estimate(
    low,
    high,
    kind="total",
    source="levels.fyi",
    url="https://www.levels.fyi/companies/acme/salaries/supply-chain",
    note=None,
):
    return base.SalaryEstimate(
        note=note,
        low=low,
        high=high,
        kind=kind,
        source=source,
        url=url,
        fetched_at=datetime.now().astimezone().isoformat(),
    )


def _chip_row(conn, salary_min, salary_max, est):
    """A queued Acme posting (+ cached estimate for its company/level) as a salary-chip row."""
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title,"
        " salary_min, salary_max) VALUES ('x','1','h','queued','Acme','Supply Chain Planner',?,?)",
        (salary_min, salary_max),
    )
    if est is not None:
        base.store_result(conn, *_cache_key("Acme", "Supply Chain Planner", "ic"), est, est.source)
    return conn.execute("SELECT id, salary_min, salary_max FROM postings").fetchone()


def test_salary_chip_levels_fyi_is_a_linked_second_chip_next_to_a_listed_salary(conn):
    row = _chip_row(conn, 140000, 160000, _estimate(221000, 354000))
    chip = _salary_chip(row, conn, 150000)
    assert chip["label"] == "$140k–$160k"  # listed salary unchanged
    assert chip["est"]["label"] == "levels.fyi ~$221k–$354k TC"
    assert chip["est"]["url"] == "https://www.levels.fyi/companies/acme/salaries/supply-chain"
    assert not chip["below_floor"]  # the listed max decides when there is one


def test_salary_chip_levels_fyi_base_and_listed_salary_decides_floor(conn):
    row = _chip_row(conn, 100000, 120000, _estimate(90000, 110000, kind="base"))
    chip = _salary_chip(row, conn, 150000)
    assert chip["est"]["label"] == "levels.fyi ~$90k–$110k base"
    assert chip["below_floor"]  # listed 120k < 150k, whatever the estimate says
    row = conn.execute("SELECT id, 200000 salary_min, 220000 salary_max FROM postings").fetchone()
    assert not _salary_chip(row, conn, 150000)["below_floor"]  # estimate under the floor is ignored


def test_salary_chip_estimate_only_has_no_listed_chip_and_estimate_decides_floor(conn):
    row = _chip_row(conn, None, None, _estimate(110000, 140000))
    chip = _salary_chip(row, conn, 150000)
    assert chip["label"] == "" and chip["est"]["label"] == "levels.fyi ~$110k–$140k TC"
    assert chip["below_floor"]
    assert not _salary_chip(row, conn, 100000)["below_floor"]


def test_salary_chip_h1b_is_the_median_with_no_link(conn):
    row = _chip_row(conn, None, None, _estimate(126000, 154000, kind="base", source="H-1B LCA", url=None))
    est = _salary_chip(row, conn, 0)["est"]
    assert est == {"label": "H-1B median ~$140k", "url": None, "tip": "from public H-1B LCA filings"}
    assert "levels.fyi" not in est["label"]


def test_salary_chip_h1b_tooltip_carries_the_filing_count_and_level_scope(conn):
    note = "H-1B median $140k from 12 filings (same job family, all levels)"
    row = _chip_row(conn, None, None, _estimate(126000, 154000, "base", "H-1B LCA", None, note))
    assert _salary_chip(row, conn, 0)["est"]["tip"] == note  # the cache round-trips the note


def test_salary_chip_none_when_nothing_cached(conn):
    row = _chip_row(conn, None, None, None)
    assert _salary_chip(row, conn, 150000) == {"label": "", "est": None, "pay": None, "below_floor": False}
    base.store_result(
        conn, *_cache_key("Acme", "Supply Chain Planner", "ic"), None, "levels.fyi"
    )  # cached miss
    assert _salary_chip(row, conn, 150000)["est"] is None


def _put_estimate(tmp_path: Path, posting_id: int, est: base.SalaryEstimate) -> None:
    conn = db.connect(Profile(name="example", dir=tmp_path / "profiles" / "example").db_path)
    r = conn.execute("SELECT company, title, seniority FROM postings WHERE id = ?", (posting_id,)).fetchone()
    base.store_result(conn, *_cache_key(r["company"], r["title"], r["seniority"] or "ic"), est, est.source)
    conn.commit()
    conn.close()


def _card(html: str, posting_id: int) -> str:
    return re.search(rf'<article class="card" id="card-{posting_id}".*?</article>', html, re.S).group(0)


def test_card_chips_listed_only_and_none(client: TestClient):
    html = client.get("/p/example/queue").text
    listed, none = _card(html, 1), _card(html, 2)
    assert "$120k–$140k" in listed and "levels.fyi" not in listed and "H-1B" not in listed
    assert "salary ?" in none and "levels.fyi" not in none


def test_card_shows_listed_salary_and_levels_fyi_link(client: TestClient, tmp_path: Path):
    url = "https://www.levels.fyi/companies/samsara/salaries/supply-chain"
    _put_estimate(tmp_path, 1, _estimate(221000, 354000, url=url))
    listed = _card(client.get("/p/example/queue").text, 1)
    assert "$120k–$140k" in listed  # the listed chip is still there ...
    assert "levels.fyi ~$221k–$354k TC" in listed  # ... and the estimate sits next to it
    link = re.search(r'<a class="badge badge-est"[^>]*>', listed).group(0)
    assert f'href="{url}"' in link and 'target="_blank"' in link and 'rel="noopener"' in link
    assert "⚠ below floor" in listed  # listed 140k < 150k floor: unchanged
    detail = client.get("/p/example/job/1", headers={"HX-Request": "true"}).text
    assert f'href="{url}"' in detail and "levels.fyi ~$221k–$354k TC" in detail  # detail pane too


def test_card_estimate_only_replaces_the_salary_placeholder(client: TestClient, tmp_path: Path):
    url = "https://www.levels.fyi/companies/nosalary/salaries/supply-chain"
    _put_estimate(tmp_path, 2, _estimate(100000, 140000, url=url))
    card = _card(client.get("/p/example/queue").text, 2)
    assert "salary ?" not in card and f'href="{url}"' in card
    assert "⚠ below floor" in card  # estimated high 140k < 150k floor: the estimate decides


def test_card_h1b_estimate_has_no_link(client: TestClient, tmp_path: Path):
    _put_estimate(tmp_path, 2, _estimate(126000, 154000, kind="base", source="H-1B LCA", url=None))
    card = _card(client.get("/p/example/queue").text, 2)
    assert "H-1B median ~$140k" in card and "from public H-1B LCA filings" in card
    assert (
        "levels.fyi" not in card and '<a class="badge badge-est"' not in card
    )  # not levels.fyi data, no page to link to


# --- contrast -----------------------------------------------------------------------------


def test_design_tokens_pass_wcag_aa():
    lines = contrast.check(CSS)
    fails = [ln for ln in lines if ln.startswith("FAIL")]
    assert not fails, "\n".join(fails)
    assert len(lines) >= 40  # both themes × every pair actually ran


def test_job_detail_serves_fragment_for_htmx_pane(client: TestClient):
    full = client.get("/p/example/job/1").text
    frag = client.get("/p/example/job/1", headers={"HX-Request": "true"}).text
    assert "<header" in full and "Description" in full
    assert "<header" not in frag and 'class="detail-head"' in frag  # pane gets the fragment only
    assert 'id="detail"' in client.get("/p/example/queue").text  # split view pane on the list pages


def test_new_profile_form_creates_profile_dir(client: TestClient, tmp_path: Path):
    tpl = tmp_path / "vault" / "Templates"
    tpl.mkdir(parents=True)
    for f in ("Profile.md", "Screening answers.md", "Base resume.md"):
        (tpl / f).write_text(f"# {f}\n")
    token = client.app.state.csrf_token
    assert client.post("/profiles", data={"name": "sis"}).status_code == 403  # CSRF still required
    resp = client.post("/profiles", data={"name": "Bad Name"}, headers={"X-CSRF-Token": token})
    assert resp.status_code == 400
    resp = client.post("/profiles", data={"name": "sis"}, headers={"X-CSRF-Token": token})
    assert resp.status_code == 200 and resp.headers["hx-redirect"] == "/p/sis/settings"
    assert (tmp_path / "profiles" / "sis" / "criteria.yaml").exists()
    assert (tmp_path / "profiles" / "sis" / ".env").exists()
    assert "sis" in client.get("/").text
    resp = client.post("/profiles", data={"name": "sis"}, headers={"X-CSRF-Token": token})
    assert resp.status_code == 400 and "already exists" in resp.text


# --- Search criteria form (criteria.yaml from the dashboard) -------------------------------

CRITERIA_URL = "/p/example/settings/criteria"
# exclude_no_sponsorship is unchecked -> absent, the way a browser posts it
CRITERIA_FORM = {
    "salary_floor": "130000", "keep_if_salary_unknown": "true", "max_age_days": "30",
    "seniority_min": "2", "seniority_max": "12", "remote": "remote_only", "us_anywhere": "true",
    "home_base": "Austin, TX", "metros": "Austin\n Dallas \n\n", "titles": "Buyer\nDemand Planner",
    "queries": "buyer", "functions": ["planning", "procurement"], "exclude_industries": "defense",
    "exclude_companies": "", "exclude_other": "unpaid", "exclude_contract": "6",
    "exclude_clearance": "true", "systems": "SAP: 3\nKinaxis", "seed_soc_prefixes": "13-1",
}  # fmt: skip


@pytest.fixture
def criteria_path(tmp_path: Path) -> Path:
    p = tmp_path / "profiles" / "example" / "criteria.yaml"
    p.write_text("functions: []\nsalary_floor: 150000\nsources: {linkedin: true}\n")
    return p


def test_criteria_form_shows_current_values(client: TestClient, criteria_path: Path):
    html = client.get("/p/example/settings").text
    assert "Search criteria" in html
    assert 'name="salary_floor" value="150000"' in html
    assert 'value="any" selected' in html  # remote default
    assert 'value="planning"' in html and 'value="backend"' in html  # both bucket files' keys


def test_criteria_save_rewrites_file_and_keeps_sources(client: TestClient, criteria_path: Path):
    token = client.app.state.csrf_token
    assert client.post(CRITERIA_URL, data=CRITERIA_FORM).status_code == 403  # CSRF still required
    resp = client.post(CRITERIA_URL, data=CRITERIA_FORM, headers={"X-CSRF-Token": token})
    assert resp.status_code == 200 and "Saved" in resp.text

    text = criteria_path.read_text()
    assert text.startswith("# Edited from the dashboard (Settings → Search criteria) on ")
    cfg = load_criteria_config(criteria_path)
    assert cfg.salary_floor == 130000 and cfg.max_age_days == 30
    assert cfg.location.remote == "remote_only" and cfg.location.metros == ["Austin", "Dallas"]
    assert cfg.functions == ["planning", "procurement"] and cfg.titles == ["Buyer", "Demand Planner"]
    assert cfg.exclude.contract == 6 and cfg.exclude.clearance is True
    assert cfg.exclude.no_sponsorship is False  # unchecked box
    assert [(s.name, s.years) for s in cfg.systems] == [("SAP", 3), ("Kinaxis", 0)]
    assert cfg.sources == {"linkedin": True}  # the source toggles' value survived the save

    html = client.get("/p/example/settings").text  # re-read from disk, no restart
    assert 'name="salary_floor" value="130000"' in html and 'value="remote_only" selected' in html


@pytest.mark.parametrize(
    ("field", "value", "msg"), [("salary_floor", "abc", "salary_floor"), ("remote", "sometimes", "location")]
)
def test_criteria_invalid_post_is_422_and_leaves_the_file_alone(
    client: TestClient, criteria_path: Path, field: str, value: str, msg: str
):
    before = criteria_path.read_text()
    resp = client.post(
        CRITERIA_URL,
        data=CRITERIA_FORM | {field: value},
        headers={"X-CSRF-Token": client.app.state.csrf_token},
    )
    assert resp.status_code == 422 and msg in resp.text
    assert 'value="Austin, TX"' in resp.text and 'value="30"' in resp.text  # submitted values kept
    assert criteria_path.read_text() == before


def test_add_company_seeds_resolves_and_lists(client: TestClient, tmp_path: Path, monkeypatch):
    from jobbot import companies

    monkeypatch.setattr(
        companies,
        "resolve",
        lambda name, website, transport: companies.Resolution(
            "greenhouse", "stripe", "stripe.com", "probe:greenhouse"
        ),
    )  # no network
    token = client.app.state.csrf_token
    resp = client.post(
        "/p/example/settings/companies",
        data={"company": "Stripe", "website": "https://stripe.com"},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 200
    assert "Stripe → greenhouse (stripe)" in resp.text
    manual = (tmp_path / "vault" / "Config" / "companies_manual.yaml").read_text()  # vault is the only copy
    assert "- {name: Stripe, website: 'https://stripe.com'}" in manual
    page = client.get("/p/example/settings").text
    assert "Companies to watch" in page and "<b>Stripe</b>" in page
    conn = sqlite3.connect(tmp_path / "profiles" / "example" / "data" / "jobbot.db")
    assert conn.execute("SELECT ats_type, ats_slug FROM companies WHERE name='Stripe'").fetchone() == (
        "greenhouse",
        "stripe",
    )
