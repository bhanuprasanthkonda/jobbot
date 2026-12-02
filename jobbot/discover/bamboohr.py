"""bamboohr discovery adapter -> RawPosting. `{slug}.bamboohr.com/careers/list` is the JSON
the public careers widget loads (result[]: id, jobOpeningName, location{city,state},
isRemote); `/careers/{id}/detail` carries the HTML description (`jobOpening.description`,
`datePosted`). Confirmed live against noorahealth.bamboohr.com while building S8 (11 postings);
an unknown subdomain 302s to the marketing site, which is what the resolver keys on."""

from __future__ import annotations

import httpx

from jobbot.config import CompanyCfg
from jobbot.discover.base import RateLimiter, RawPosting, ResponseCache, Source, strip_html


class BambooHRSource(Source):
    name = "bamboohr"

    def __init__(self, company: CompanyCfg, http: httpx.Client, cache: ResponseCache, limiter: RateLimiter):
        super().__init__(http, cache, limiter)
        self.company = company

    @property
    def _base(self) -> str:
        return f"https://{self.company.slug}.bamboohr.com/careers"

    def fetch(self) -> list[RawPosting]:
        listing = self.get_json(f"{self._base}/list", headers={"Accept": "application/json"})
        out = []
        for j in listing.get("result", []):
            detail = self.get_json(f"{self._base}/{j['id']}/detail", headers={"Accept": "application/json"})
            out.append(self._to_posting(j, (detail.get("result") or {}).get("jobOpening") or {}))
        return out

    def _to_posting(self, j: dict, info: dict) -> RawPosting:
        loc = j.get("location") or {}
        location = ", ".join(p for p in (loc.get("city"), loc.get("state")) if p) or None
        url = f"{self._base}/{j['id']}"
        return RawPosting(
            source="bamboohr",
            external_id=str(j["id"]),
            url=url,
            company=self.company.name,
            title=j.get("jobOpeningName", ""),
            location=location,
            remote=j.get("isRemote") or None,
            description=strip_html(info.get("description", "")),
            ats_type="bamboohr",
            apply_url=url,
            posted_at=info.get("datePosted"),
        )
