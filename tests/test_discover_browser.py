"""S4: LinkedIn/Indeed browser adapters. Extraction is tested against real (headless)
Playwright pages loaded with `page.set_content(fixture_html)` — real DOM APIs, zero network,
per CLAUDE.md ("Tests use recorded fixtures... never live network calls"). Orchestration
(`run_browser_search`, anti-ban detection, state persistence, ATS resolution) is tested with
plain Python fakes/fixtures so it doesn't need a browser at all."""

from __future__ import annotations

from datetime import UTC
from pathlib import Path

import pytest

from jobbot.discover import browser, indeed, linkedin
from jobbot.discover.browser import BrowserBlocked

FIXTURES = Path(__file__).parent / "fixtures" / "discover"


# --- extraction: real headless Playwright page, fixture HTML, no network -----------------


@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        p = b.new_page()
        yield p
        b.close()


def test_extract_linkedin(page):
    page.set_content((FIXTURES / "linkedin_search.html").read_text())
    postings = linkedin.extract(page)
    assert len(postings) == 2  # the incomplete (no data-entity-urn) card is skipped

    p = postings[0]
    assert p.source == "linkedin"
    assert p.external_id == "3901234567"
    assert p.title == "Senior Backend Engineer"
    assert p.company == "Acme Corp"
    assert p.location == "Austin, TX"
    assert p.url == "https://www.linkedin.com/jobs/view/3901234567"
    # opportunistic external link: the card's only non-linkedin.com anchor
    assert p.apply_url == "https://boards.greenhouse.io/acme/jobs/8172487"

    p2 = postings[1]
    assert p2.external_id == "3901234999"
    assert p2.apply_url is None  # no external link on this card -> kept


def test_extract_indeed(page):
    page.set_content((FIXTURES / "indeed_search.html").read_text())
    postings = indeed.extract(page)
    assert len(postings) == 2  # the card with no jk anywhere is skipped

    p = postings[0]
    assert p.source == "indeed"
    assert p.external_id == "abc123def456"
    assert p.title == "Platform Engineer"
    assert p.company == "Acme Manufacturing"
    assert p.location == "Detroit, MI"
    assert p.url == "https://www.indeed.com/rc/clk?jk=abc123def456&fccid=x"
    assert p.apply_url == "https://jobs.lever.co/acme/def-456"

    p2 = postings[1]
    assert p2.external_id == "zzz999"
    assert p2.apply_url is None


def test_search_urls_include_query_and_paging():
    assert "keywords=backend" in linkedin.search_url("backend", 0)
    assert "start=25" in linkedin.search_url("backend", 1)
    assert "q=backend" in indeed.search_url("backend", 0)
    assert "start=10" in indeed.search_url("backend", 1)


# --- anti-ban detection --------------------------------------------------------------------


def test_detect_block_on_429_response():
    class Resp:
        status = 429

    class Pg:
        url = "https://www.linkedin.com/jobs/search/"

        def content(self):
            return "<html></html>"

    assert browser.detect_block(Pg(), Resp()) == "http 429"


def test_detect_block_on_login_redirect():
    class Pg:
        url = "https://www.linkedin.com/authwall?trk=x"

        def content(self):
            return "<html></html>"

    assert browser.detect_block(Pg()) == "login redirect"


def test_detect_block_on_captcha_marker():
    class Pg:
        url = "https://www.indeed.com/jobs?q=x"

        def content(self):
            return "please complete this captcha to continue"

    assert browser.detect_block(Pg()) == "marker: captcha"


def test_detect_block_none_on_clean_page():
    class Pg:
        url = "https://www.indeed.com/jobs?q=x"

        def content(self):
            return "<html>normal results</html>"

    assert browser.detect_block(Pg()) is None


# --- run_browser_search orchestration (fake context/page, no real browser) ---------------


class _FakeResponse:
    def __init__(self, status: int = 200):
        self.status = status


class _FakeMouse:
    def wheel(self, dx: int, dy: int) -> None:
        pass


class _FakePage:
    def __init__(self, content: str = "ok"):
        self.url = "https://example.com/search"
        self.mouse = _FakeMouse()
        self._content = content
        self.closed = False

    def goto(self, url: str, wait_until: str | None = None) -> _FakeResponse:
        return _FakeResponse()

    def content(self) -> str:
        return self._content

    def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self, pages: list[_FakePage]):
        self._pages = list(pages)

    def new_page(self) -> _FakePage:
        return self._pages.pop(0)


def test_run_browser_search_paces_between_queries_and_stops_on_empty_page():
    sleeps: list[float] = []
    pages_seen = [_FakePage(), _FakePage()]
    context = _FakeContext(pages_seen)
    # first query's page yields one posting then an empty page (stop before max_pages);
    # second query's page yields nothing immediately.
    call_counts = {"n": 0}

    def extract(pg):
        call_counts["n"] += 1
        return [object()] if call_counts["n"] == 1 else []

    result = browser.run_browser_search(
        context,
        "linkedin",
        ["query one", "query two"],
        lambda q, p: f"https://x/{q}/{p}",
        extract,
        sleep=sleeps.append,
    )
    assert len(result) == 1
    assert pages_seen[0].closed and pages_seen[1].closed
    # one 90s pacing sleep between the two queries (not after the last one)
    assert 90.0 in sleeps


def test_run_browser_search_raises_blocked_and_stops():
    context = _FakeContext([_FakePage(content="please solve this captcha")])
    with pytest.raises(BrowserBlocked, match="captcha"):
        browser.run_browser_search(
            context, "linkedin", ["q"], lambda q, p: "https://x", lambda pg: [], sleep=lambda s: None
        )


# --- resolve_ats ---------------------------------------------------------------------------


def test_resolve_ats_greenhouse_board_host():
    assert browser.resolve_ats("https://boards.greenhouse.io/acme/jobs/8172487") == ("greenhouse", "acme")


def test_resolve_ats_lever():
    assert browser.resolve_ats("https://jobs.lever.co/acme/abc-123") == ("lever", "acme")


def test_resolve_ats_ashby():
    assert browser.resolve_ats("https://jobs.ashbyhq.com/acme/34413f8d") == ("ashby", "acme")


def test_resolve_ats_smartrecruiters():
    hit = browser.resolve_ats("https://jobs.smartrecruiters.com/Acme/74400014")
    assert hit == ("smartrecruiters", "Acme")


def test_resolve_ats_none_for_embedded_domain():
    # greenhouse embedded on the company's own domain (gh_jid query param) has no slug to
    # recover from the URL alone — deliberately left unresolved (see browser.py docstring)
    assert browser.resolve_ats("https://acme.example.com/jobs/search?gh_jid=8172487") is None


def test_resolve_ats_none_for_workday():
    assert browser.resolve_ats("https://acme.wd5.myworkdayjobs.com/acmecareers/job/x/y_R001") is None


def test_resolve_ats_none_for_no_url():
    assert browser.resolve_ats(None) is None


# --- persisted state: due / blocked / mark_run --------------------------------------------


def test_state_roundtrip_due_block_mark(tmp_path):
    state = browser.load_state(tmp_path)
    assert state == {}
    assert browser.due(state, "linkedin") is True  # never run -> always due
    assert browser.is_blocked(state, "linkedin") is False

    browser.mark_run(state, "linkedin")
    browser.save_state(tmp_path, state)
    reloaded = browser.load_state(tmp_path)
    assert browser.due(reloaded, "linkedin", min_interval_hours=3) is False  # just ran

    browser.block(reloaded, "linkedin", "captcha", hours=24)
    assert browser.is_blocked(reloaded, "linkedin") is True
    assert reloaded["linkedin"]["reason"] == "captcha"


def test_due_true_after_interval_elapses(tmp_path):
    from datetime import datetime, timedelta

    state = {"linkedin": {"last_run": (datetime.now(UTC) - timedelta(hours=4)).isoformat()}}
    assert browser.due(state, "linkedin", min_interval_hours=3) is True


def test_is_blocked_false_after_block_expires():
    from datetime import datetime, timedelta

    state = {"linkedin": {"blocked_until": (datetime.now(UTC) - timedelta(hours=1)).isoformat()}}
    assert browser.is_blocked(state, "linkedin") is False
