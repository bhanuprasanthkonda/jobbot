"""greenhouse discovery adapter -> RawPosting. One call per company; `content=true` returns
the full HTML description inline, so no per-job detail fetch is needed."""

from __future__ import annotations

import httpx

from jobbot.config import CompanyCfg
from jobbot.discover.base import RateLimiter, RawPosting, ResponseCache, Source, strip_html


class GreenhouseSource(Source):
    name = "greenhouse"

    def __init__(self, company: CompanyCfg, http: httpx.Client, cache: ResponseCache, limiter: RateLimiter):
        super().__init__(http, cache, limiter)
        self.company = company

    def fetch(self) -> list[RawPosting]:
        data = self.get_json(
            f"https://boards-api.greenhouse.io/v1/boards/{self.company.slug}/jobs",
            params={"content": "true"},
        )
        return [self._to_posting(j) for j in data.get("jobs", [])]

    def _to_posting(self, j: dict) -> RawPosting:
        return RawPosting(
            source="greenhouse",
            external_id=str(j["id"]),
            url=j.get("absolute_url"),
            company=self.company.name,
            title=j.get("title", ""),
            location=(j.get("location") or {}).get("name"),
            description=strip_html(j.get("content", "")),
            ats_type="greenhouse",
            apply_url=j.get("absolute_url"),
            posted_at=j.get("updated_at") or j.get("first_published"),
        )
