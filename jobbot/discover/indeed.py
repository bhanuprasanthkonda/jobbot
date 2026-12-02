"""Indeed discovery only (persistent Playwright profile, read search results). Never
applies — CLAUDE.md hard rule 3. Extraction (`extract`) is a pure function over an already-
loaded Playwright `page` — tested against `page.set_content(fixture_html)`, no live network
call, same as `jobbot/discover/linkedin.py`."""

from __future__ import annotations

import re
from urllib.parse import urlencode, urljoin

from jobbot.discover import browser
from jobbot.discover.base import RawPosting

DOMAIN = "indeed.com"

_JK_RE = re.compile(r"[?&]jk=([a-f0-9]+)")


def search_url(query: str, page_num: int) -> str:
    params = {"q": query, "l": "United States", "start": page_num * 10}
    return "https://www.indeed.com/jobs?" + urlencode(params)


def extract(page) -> list[RawPosting]:
    out = []
    for card in page.query_selector_all("div.job_seen_beacon"):
        title_el = card.query_selector("h2.jobTitle")
        link_el = card.query_selector("h2.jobTitle a[href]")
        company_el = card.query_selector('[data-testid="company-name"]')
        location_el = card.query_selector('[data-testid="text-location"]')
        if not (title_el and link_el):
            continue
        href = link_el.get_attribute("href") or ""
        m = _JK_RE.search(href)
        jk = m.group(1) if m else card.get_attribute("data-jk")
        if not jk:
            continue
        out.append(
            RawPosting(
                source="indeed",
                external_id=jk,
                url=urljoin("https://www.indeed.com", href),
                company=company_el.inner_text().strip() if company_el else "",
                title=title_el.inner_text().strip(),
                location=location_el.inner_text().strip() if location_el else None,
                description="",
                apply_url=browser.find_external_link(card, DOMAIN),
            )
        )
    return out


def fetch(context, queries: list[str], **kwargs) -> list[RawPosting]:
    return browser.run_browser_search(context, "indeed", queries, search_url, extract, **kwargs)
