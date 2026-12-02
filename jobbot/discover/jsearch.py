"""jsearch (RapidAPI) discovery adapter -> RawPosting. Free tier is ~200 req/month, so this
enforces a hard `max_requests_per_day` guard (from sources.yaml `aggregators.jsearch`) on
top of the cache — a cache hit costs nothing, a real call does. Discovery only, like adzuna."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

import httpx

from jobbot.discover.base import RateLimiter, RawPosting, ResponseCache, Source, strip_html

API_URL = "https://jsearch.p.rapidapi.com/search"


class QuotaExceeded(RuntimeError):
    pass


class JSearchSource(Source):
    name = "jsearch"

    def __init__(
        self,
        query: str,
        api_key: str,
        http: httpx.Client,
        cache: ResponseCache,
        limiter: RateLimiter,
        max_requests_per_day: int,
        quota_dir: Path,
    ):
        super().__init__(http, cache, limiter)
        self.query, self.api_key = query, api_key
        self.max_requests_per_day = max_requests_per_day
        self.quota_path = quota_dir / "jsearch_quota.json"

    def _bump_quota(self) -> None:
        today = date.today().isoformat()
        state = {"date": today, "count": 0}
        if self.quota_path.exists():
            saved = json.loads(self.quota_path.read_text())
            if saved.get("date") == today:
                state = saved
        if state["count"] >= self.max_requests_per_day:
            raise QuotaExceeded(f"jsearch: {self.max_requests_per_day}/day quota reached")
        state["count"] += 1
        self.quota_path.write_text(json.dumps(state))

    def fetch(self) -> list[RawPosting]:
        params = {"query": self.query, "num_pages": "1"}
        cache_key = API_URL + "?" + urlencode(sorted(params.items()))
        if self.cache.get(cache_key) is None:
            self._bump_quota()
        data = self.get_json(
            API_URL,
            params=params,
            headers={"X-RapidAPI-Key": self.api_key, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"},
        )
        return [self._to_posting(j) for j in data.get("data", [])]

    def _to_posting(self, j: dict) -> RawPosting:
        location = ", ".join(p for p in [j.get("job_city"), j.get("job_state"), j.get("job_country")] if p)
        return RawPosting(
            source="jsearch",
            external_id=str(j["job_id"]),
            url=j.get("job_apply_link"),
            company=j.get("employer_name", ""),
            title=j.get("job_title", ""),
            location=location or None,
            remote=j.get("job_is_remote"),
            salary_min=int(j["job_min_salary"]) if j.get("job_min_salary") else None,
            salary_max=int(j["job_max_salary"]) if j.get("job_max_salary") else None,
            salary_currency=j.get("job_salary_currency") or "USD",
            description=strip_html(j.get("job_description", "")),
            apply_url=j.get("job_apply_link"),
            posted_at=j.get("job_posted_at_datetime_utc"),
        )
