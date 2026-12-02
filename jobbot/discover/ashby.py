"""ashby discovery adapter -> RawPosting. One call per company; `descriptionHtml` and
`applyUrl` are included inline, so no per-job detail fetch is needed."""

from __future__ import annotations

import httpx

from jobbot.config import CompanyCfg
from jobbot.discover.base import RateLimiter, RawPosting, ResponseCache, Source, strip_html


class AshbySource(Source):
    name = "ashby"

    def __init__(self, company: CompanyCfg, http: httpx.Client, cache: ResponseCache, limiter: RateLimiter):
        super().__init__(http, cache, limiter)
        self.company = company

    def fetch(self) -> list[RawPosting]:
        data = self.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{self.company.slug}")
        return [self._to_posting(j) for j in data.get("jobs", [])]

    def _to_posting(self, j: dict) -> RawPosting:
        return RawPosting(
            source="ashby",
            external_id=str(j["id"]),
            url=j.get("jobUrl"),
            company=self.company.name,
            title=j.get("title", ""),
            location=j.get("location"),
            remote=j.get("isRemote"),
            description=strip_html(j.get("descriptionHtml") or j.get("descriptionPlain", "")),
            ats_type="ashby",
            apply_url=j.get("applyUrl") or j.get("jobUrl"),
            posted_at=j.get("publishedAt"),
        )
