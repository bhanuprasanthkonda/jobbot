"""adzuna discovery adapter -> RawPosting. Discovery only: `apply_url` is Adzuna's redirect
link, not the company's own ATS. Dedupe (jobbot/discover/pipeline.py) resolves an Adzuna hit
to the real ATS posting automatically whenever the same (company, title, city) also comes
back from a Greenhouse/Lever/Ashby/SmartRecruiters/Workday adapter; if it doesn't, the
redirect link is what's stored."""

from __future__ import annotations

import httpx

from jobbot.discover.base import RateLimiter, RawPosting, ResponseCache, Source, strip_html


class AdzunaSource(Source):
    name = "adzuna"

    def __init__(
        self,
        query: str,
        app_id: str,
        app_key: str,
        http: httpx.Client,
        cache: ResponseCache,
        limiter: RateLimiter,
        country: str = "us",
        salary_min: int | None = None,
    ):
        super().__init__(http, cache, limiter)
        self.query, self.app_id, self.app_key = query, app_id, app_key
        self.country, self.salary_min = country, salary_min

    def fetch(self) -> list[RawPosting]:
        params = {
            "app_id": self.app_id,
            "app_key": self.app_key,
            "what": self.query,
            "where": "us",
            "content-type": "application/json",
        }
        if self.salary_min:
            params["salary_min"] = self.salary_min
        data = self.get_json(f"https://api.adzuna.com/v1/api/jobs/{self.country}/search/1", params=params)
        return [self._to_posting(r) for r in data.get("results", [])]

    def _to_posting(self, r: dict) -> RawPosting:
        return RawPosting(
            source="adzuna",
            external_id=str(r["id"]),
            url=r.get("redirect_url"),
            company=(r.get("company") or {}).get("display_name", ""),
            title=r.get("title", ""),
            location=(r.get("location") or {}).get("display_name"),
            salary_min=int(r["salary_min"]) if r.get("salary_min") else None,
            salary_max=int(r["salary_max"]) if r.get("salary_max") else None,
            salary_currency="USD",
            description=strip_html(r.get("description", "")),
            apply_url=r.get("redirect_url"),
            posted_at=r.get("created"),
        )
