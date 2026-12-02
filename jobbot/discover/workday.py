"""workday discovery adapter -> RawPosting. POSTs the tenant's cxs search endpoint once per
saved `criteria.yaml queries` entry (an unfiltered search only returns the board's first
PAGE_LIMIT postings, which for a large tenant is almost never the profile's roles), dedupes
the results by externalPath, then GETs each unique job's own cxs URL for the real
description. Tenant/wd-pod/site come from sources.yaml; wd is the pod like "wd5" (Workday
shards tenants across wd1..wd5+).

ponytail: one page (PAGE_LIMIT postings) per query, no pagination or facet filtering — add
if a tenant's relevant postings for a single query don't fit on one page.
"""

from __future__ import annotations

import httpx

from jobbot.config import CompanyCfg
from jobbot.discover.base import RateLimiter, RawPosting, ResponseCache, Source, strip_html

PAGE_LIMIT = 50


class WorkdaySource(Source):
    name = "workday"

    def __init__(
        self,
        company: CompanyCfg,
        http: httpx.Client,
        cache: ResponseCache,
        limiter: RateLimiter,
        queries: list[str] | None = None,
    ):
        super().__init__(http, cache, limiter)
        self.company = company
        self.queries = queries or [""]

    @property
    def _base(self) -> str:
        c = self.company
        return f"https://{c.tenant}.{c.wd}.myworkdayjobs.com"

    def fetch(self) -> list[RawPosting]:
        c = self.company
        by_path: dict[str, dict] = {}
        for q in self.queries:
            listing = self.post_json(
                f"{self._base}/wday/cxs/{c.tenant}/{c.site}/jobs",
                {"limit": PAGE_LIMIT, "offset": 0, "searchText": q},
            )
            for j in listing.get("jobPostings", []):
                by_path.setdefault(j["externalPath"], j)
        out = []
        for path, j in by_path.items():
            detail = self.get_json(f"{self._base}/wday/cxs/{c.tenant}/{c.site}{path}")
            out.append(self._to_posting(j, detail.get("jobPostingInfo", {})))
        return out

    def _to_posting(self, j: dict, info: dict) -> RawPosting:
        req_id = (j.get("bulletFields") or [None])[0] or j["externalPath"]
        apply_url = info.get("externalUrl") or f"{self._base}/{self.company.site}{j['externalPath']}"
        return RawPosting(
            source="workday",
            external_id=str(req_id),
            url=apply_url,
            company=self.company.name,
            title=j.get("title", ""),
            location=j.get("locationsText") or info.get("location"),
            description=strip_html(info.get("jobDescription", "")),
            ats_type="workday",
            apply_url=apply_url,
            posted_at=info.get("startDate"),
        )
