"""LinkedIn discovery only (persistent Playwright profile, read search results). Never
applies — CLAUDE.md hard rule 3. Extraction (`extract`) is a pure function over an already-
loaded Playwright `page`, so it's tested the same way whether the page came from a real
`goto()` or `page.set_content(fixture_html)` — no live network call either way."""

from __future__ import annotations

import re
from urllib.parse import urlencode

from jobbot.discover import browser
from jobbot.discover.base import RawPosting

DOMAIN = "linkedin.com"

_ENTITY_URN_RE = re.compile(r"urn:li:jobPosting:(\d+)")


def search_url(query: str, page_num: int) -> str:
    params = {"keywords": query, "location": "United States", "start": page_num * 25}
    return "https://www.linkedin.com/jobs/search/?" + urlencode(params)


def extract(page) -> list[RawPosting]:
    out = []
    for card in page.query_selector_all("div.base-card[data-entity-urn]"):
        urn = card.get_attribute("data-entity-urn") or ""
        m = _ENTITY_URN_RE.search(urn)
        title_el = card.query_selector(".base-search-card__title")
        company_el = card.query_selector(".base-search-card__subtitle")
        location_el = card.query_selector(".job-search-card__location")
        link_el = card.query_selector("a.base-card__full-link") or card.query_selector("a[href]")
        if not (m and title_el and company_el and link_el):
            continue
        out.append(
            RawPosting(
                source="linkedin",
                external_id=m.group(1),
                url=link_el.get_attribute("href"),
                company=company_el.inner_text().strip(),
                title=title_el.inner_text().strip(),
                location=location_el.inner_text().strip() if location_el else None,
                description="",
                apply_url=browser.find_external_link(card, DOMAIN),
            )
        )
    return out


def fetch(context, queries: list[str], **kwargs) -> list[RawPosting]:
    return browser.run_browser_search(context, "linkedin", queries, search_url, extract, **kwargs)
