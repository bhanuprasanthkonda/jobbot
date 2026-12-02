"""levels.fyi salary estimates via its markdown-page trick: appending `.md` to any
/companies/<slug>/salaries/<family> URL serves a compact markdown summary instead of the full
React app - verified live (2026-09-14, plain HTTPS GET, normal browser UA):
https://www.levels.fyi/companies/samsara/salaries/software-engineer.md -> 200, plain text.
An unknown company slug or title family 404s (confirmed against a made-up slug) rather than
erroring, so a 404 just means "no data", not "blocked".

No Playwright fallback: the .md trick works, so the spec's "fall back to Playwright HTML
scraping" branch never triggers. If levels.fyi ever stops serving .md pages, `lookup()`
degrades to always returning None (CLAUDE.md rule 6 - back off, don't fight a site that
changed its mind), not a wall of Playwright bot-detection failures. See HANDOFF.md.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import httpx

from jobbot.discover.base import RateLimiter
from jobbot.salary.base import SalaryEstimate, company_slug_candidates

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko)"
    " Chrome/128.0.0.0 Safari/537.36"
)

# Title -> levels.fyi family slug, most specific keyword first. Ordered lists (not a dict) so
# a title matching several keywords still gets the more specific family first (e.g. "data
# engineer" before the generic "engineer" catch wouldn't even be here - there is no generic
# catch, on purpose: an unmatched title returns None rather than guessing "software-engineer"
# for a title that never said so).
_FAMILY_KEYWORDS: list[tuple[str, list[str]]] = [
    ("data-engineer", ["data engineer", "data platform", "analytics engineer", "etl engineer"]),
    (
        "software-engineer",
        [
            "software engineer",
            "software development engineer",
            "backend engineer",
            "back-end engineer",
            "back end engineer",
            "full stack engineer",
            "full-stack engineer",
            "fullstack engineer",
            "frontend engineer",
            "front-end engineer",
            "front end engineer",
            "platform engineer",
            "cloud engineer",
            "devops engineer",
            "site reliability engineer",
            "infrastructure engineer",
            "python developer",
            ".net developer",
            "developer",
        ],
    ),  # fmt: skip
    ("data-analyst", ["data analyst"]),
    ("business-analyst", ["business analyst"]),
    ("product-manager", ["product manager"]),
    ("program-manager", ["program manager", "project manager"]),
    (
        "supply-chain",
        [
            "supply chain",
            "supply planner",
            "demand planner",
            "s&op",
            "procurement",
            "sourcing",
            "purchasing",
            "buyer",
            "category manager",
            "logistics",
            "distribution center",
            "warehouse",
            "fulfillment",
            "3pl",
            "transportation",
        ],
    ),  # fmt: skip
    ("operations", ["operations manager", "operations analyst"]),
]

# On a 404, worth one retry against a closely related family before giving up entirely
# (spec: "data-engineer ... on 404 fall back to software-engineer"). Nothing else falls back -
# a supply-chain title 404ing means no data for that company, not "try software-engineer".
_FAMILY_FALLBACK = {"data-engineer": "software-engineer"}


def _title_families(title: str) -> list[str]:
    low = title.lower()
    for family, keywords in _FAMILY_KEYWORDS:
        if any(kw in low for kw in keywords):
            fallback = _FAMILY_FALLBACK.get(family)
            return [family, fallback] if fallback else [family]
    return []


def primary_family(title: str) -> str | None:
    """The single family a title maps to, for cache-key purposes (jobbot.salary._cache_key) -
    always the most specific match, independent of whichever family a live lookup actually
    resolved data from."""
    families = _title_families(title)
    return families[0] if families else None


_LEVEL_ROW_RE = re.compile(r"^\|\s*([^|]+?)\s*\|\s*\$?([\d,]+)\s*\|")


def _parse_table(md: str, header: str) -> list[tuple[str, int]]:
    """[(level_name, dollars), ...] in table order, from the section starting at `header`
    (e.g. "### Levels Breakdown") up to the next `---` divider."""
    start = md.find(header)
    if start == -1:
        return []
    section = md[start:]
    end = section.find("\n---", 1)
    body = section[:end] if end != -1 else section
    rows = []
    for line in body.splitlines():
        m = _LEVEL_ROW_RE.match(line)
        if m and m.group(1).strip().lower() not in ("level", "---"):
            rows.append((m.group(1).strip(), int(m.group(2).replace(",", ""))))
    return rows


def _pick_level(levels: list[tuple[str, int]], seniority: str) -> tuple[int, int] | None:
    """(index, dollars) for the level matching our seniority bucket. ic -> the lowest level.
    senior_ic (and anything we have no rule for) -> the level whose name says "Senior", else
    the second-lowest level - some companies report bare numeric level codes (P20/P30/...)
    with no seniority words in them at all.

    ponytail: doesn't parse the FAQ sentence that sometimes spells out the exact level for
    "Senior <title>" (more precise for numeric-coded levels) - the name-match/second-lowest
    heuristic above is what the spec asks for; upgrade to FAQ-sentence parsing if the
    heuristic picks the wrong level often in practice.
    """
    if not levels:
        return None
    if seniority == "ic":
        return 0, levels[0][1]
    for i, (name, dollars) in enumerate(levels):
        if "senior" in name.lower():
            return i, dollars
    i = 1 if len(levels) > 1 else 0
    return i, levels[i][1]


def _band(levels: list[tuple[str, int]], idx: int) -> tuple[int, int]:
    """low/high around the picked level: the level below/above's real median where one
    exists, else a +-10% pad at the ends of the table. The .md summary only reports one
    median per level (no percentile spread within a level), so bracketing by adjacent real
    levels is the least-invented way to turn a point estimate into a range."""
    low = levels[idx - 1][1] if idx > 0 else int(levels[idx][1] * 0.9)
    high = levels[idx + 1][1] if idx + 1 < len(levels) else int(levels[idx][1] * 1.1)
    return low, high


class LevelsFyiProvider:
    name = "levels.fyi"

    def __init__(self, timeout: float = 10.0, rate_limit_s: float = 5.0):
        self._http = httpx.Client(timeout=timeout, follow_redirects=True)
        self._limiter = RateLimiter(min_interval_s=rate_limit_s)

    def _get_md(self, slug: str, family: str) -> str | None:
        url = f"https://www.levels.fyi/companies/{slug}/salaries/{family}.md"
        self._limiter.wait(self.name)
        try:
            resp = self._http.get(url, headers={"User-Agent": USER_AGENT})
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            # 403/429 (blocked - back off, don't retry) and 404 (no such company/family) both
            # just mean "no data" here; CLAUDE.md rule 6 says give up, not fight it.
            return None
        return resp.text

    def _parse(self, md: str, seniority: str, slug: str, family: str) -> SalaryEstimate | None:
        base_rows = _parse_table(md, "### Base Salary Breakdown") or _parse_table(
            md, "### Base Pay Breakdown"
        )
        total_rows = _parse_table(md, "### Levels Breakdown")
        rows, kind = (base_rows, "base") if base_rows else (total_rows, "total")
        picked = _pick_level(rows, seniority)
        if picked is None:
            return None
        idx, _ = picked
        low, high = _band(rows, idx)
        return SalaryEstimate(
            low=low,
            high=high,
            kind=kind,  # type: ignore[arg-type]
            source=self.name,
            url=f"https://www.levels.fyi/companies/{slug}/salaries/{family}",
            fetched_at=datetime.now(UTC).isoformat(),
        )

    def lookup(
        self, *, company: str, title: str, seniority: str, location: str | None = None
    ) -> SalaryEstimate | None:
        families = _title_families(title)
        if not families:
            return None
        slugs = company_slug_candidates(company)
        for family in families:
            for slug in slugs:
                md = self._get_md(slug, family)
                if md is None:
                    continue
                result = self._parse(md, seniority, slug, family)
                if result is not None:
                    return result
        return None
