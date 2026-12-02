"""lever discovery adapter -> RawPosting. One call per company returns the full posting
list with description included, so no per-job detail fetch is needed."""

from __future__ import annotations

import httpx

from jobbot.config import CompanyCfg
from jobbot.discover.base import RateLimiter, RawPosting, ResponseCache, Source, strip_html


class LeverSource(Source):
    name = "lever"

    def __init__(self, company: CompanyCfg, http: httpx.Client, cache: ResponseCache, limiter: RateLimiter):
        super().__init__(http, cache, limiter)
        self.company = company

    def fetch(self) -> list[RawPosting]:
        data = self.get_json(f"https://api.lever.co/v0/postings/{self.company.slug}", params={"mode": "json"})
        return [self._to_posting(j) for j in data]

    def _to_posting(self, j: dict) -> RawPosting:
        cats = j.get("categories") or {}
        lists_text = "\n\n".join(
            f"{item.get('text', '')}\n{strip_html(item.get('content', ''))}"
            for item in (j.get("lists") or [])
        )
        description = strip_html(j.get("description", "")) + ("\n\n" + lists_text if lists_text else "")
        return RawPosting(
            source="lever",
            external_id=str(j["id"]),
            url=j.get("hostedUrl"),
            company=self.company.name,
            title=j.get("text", ""),
            location=cats.get("location"),
            description=description,
            ats_type="lever",
            apply_url=j.get("applyUrl") or j.get("hostedUrl"),
            posted_at=str(j.get("createdAt")) if j.get("createdAt") else None,
        )
