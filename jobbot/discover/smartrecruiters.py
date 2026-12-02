"""smartrecruiters discovery adapter -> RawPosting. The list endpoint has no description or
apply_url (confirmed against the live API); both live only on the per-posting detail
endpoint, so this adapter makes one extra GET per posting. The shared cache+limiter make
that safe, but a first run against a large board is slow.

ponytail: single page, capped at PAGE_LIMIT postings, no pagination — add if a company's
supply-chain-relevant postings don't fit on one page.
"""

from __future__ import annotations

import httpx

from jobbot.config import CompanyCfg
from jobbot.discover.base import RateLimiter, RawPosting, ResponseCache, Source, strip_html

PAGE_LIMIT = 50


class SmartRecruitersSource(Source):
    name = "smartrecruiters"

    def __init__(self, company: CompanyCfg, http: httpx.Client, cache: ResponseCache, limiter: RateLimiter):
        super().__init__(http, cache, limiter)
        self.company = company

    def fetch(self) -> list[RawPosting]:
        base = f"https://api.smartrecruiters.com/v1/companies/{self.company.id}/postings"
        listing = self.get_json(base, params={"limit": PAGE_LIMIT})
        out = []
        for item in listing.get("content", []):
            detail = self.get_json(f"{base}/{item['id']}")
            out.append(self._to_posting(item, detail))
        return out

    def _to_posting(self, item: dict, detail: dict) -> RawPosting:
        loc = item.get("location") or {}
        city_country = ", ".join(p for p in [loc.get("city"), loc.get("country")] if p)
        sections = ((detail.get("jobAd") or {}).get("sections")) or {}
        description = "\n\n".join(
            strip_html(sections[key]["text"])
            for key in ("jobDescription", "qualifications", "additionalInformation")
            if sections.get(key, {}).get("text")
        )
        apply_url = detail.get("applyUrl") or detail.get("postingUrl")
        return RawPosting(
            source="smartrecruiters",
            external_id=str(item["id"]),
            url=detail.get("postingUrl"),
            company=self.company.name,
            title=item.get("name", ""),
            location=city_country or None,
            remote=loc.get("remote"),
            description=description,
            ats_type="smartrecruiters",
            apply_url=apply_url,
            posted_at=item.get("releasedDate"),
        )
