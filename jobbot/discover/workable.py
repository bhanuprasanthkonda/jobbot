"""workable discovery adapter -> RawPosting. v3 POST lists (title/shortcode/location/
published only; confirmed live 2026-09-14), v2 GET per job gives description +
requirements. Same one-extra-GET-per-posting shape as smartrecruiters."""

from __future__ import annotations

import httpx

from jobbot.config import CompanyCfg
from jobbot.discover.base import RateLimiter, RawPosting, ResponseCache, Source, strip_html


class WorkableSource(Source):
    name = "workable"

    def __init__(self, company: CompanyCfg, http: httpx.Client, cache: ResponseCache, limiter: RateLimiter):
        super().__init__(http, cache, limiter)
        self.company = company

    def fetch(self) -> list[RawPosting]:
        base = f"https://apply.workable.com/api/v3/accounts/{self.company.slug}/jobs"
        listing = self.post_json(
            base, {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        )
        out = []
        for j in listing.get("results", []):
            detail = self.get_json(
                f"https://apply.workable.com/api/v2/accounts/{self.company.slug}/jobs/{j['shortcode']}"
            )
            out.append(self._to_posting(j, detail))
        return out

    def _to_posting(self, j: dict, detail: dict) -> RawPosting:
        loc = j.get("location") or {}
        location = ", ".join(p for p in (loc.get("city"), loc.get("region")) if p) or loc.get("country")
        url = f"https://apply.workable.com/{self.company.slug}/j/{j['shortcode']}/"
        return RawPosting(
            source="workable",
            external_id=str(j["shortcode"]),
            url=url,
            company=self.company.name,
            title=j.get("title", ""),
            location=location,
            remote=j.get("remote") or j.get("workplace") == "remote" or None,
            description=strip_html(detail.get("description", "")),
            requirements=strip_html(detail.get("requirements")) or None,
            ats_type="workable",
            apply_url=url,
            posted_at=j.get("published"),
        )
