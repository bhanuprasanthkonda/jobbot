"""Shared discovery primitives: RawPosting, the Source ABC (cached + rate-limited HTTP),
the on-disk response cache, and the HTML-to-text / dedupe-hash helpers every adapter uses."""

from __future__ import annotations

import hashlib
import html
import json
import re
import time
from abc import ABC, abstractmethod
from pathlib import Path
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel


class RawPosting(BaseModel):
    """What every discovery adapter returns. Maps 1:1 onto the `postings` table (minus id)."""

    source: str
    external_id: str
    url: str | None = None
    company: str
    title: str
    location: str | None = None
    remote: bool | None = None
    salary_min: int | None = None
    salary_max: int | None = None
    salary_currency: str | None = None
    description: str = ""
    requirements: str | None = None
    ats_type: str | None = None
    apply_url: str | None = None
    posted_at: str | None = None


class RateLimiter:
    """Per-key minimum interval between calls. One instance shared across all sources in a
    run so every adapter hitting the same host is throttled together (CLAUDE.md rule 6)."""

    def __init__(self, min_interval_s: float = 1.0):
        self.min_interval_s = min_interval_s
        self._last: dict[str, float] = {}

    def wait(self, key: str) -> None:
        now = time.monotonic()
        last = self._last.get(key)
        if last is not None:
            remaining = self.min_interval_s - (now - last)
            if remaining > 0:
                time.sleep(remaining)
        self._last[key] = time.monotonic()


class ResponseCache:
    """Flat-file JSON cache, keyed by request identity, TTL-expired on read.

    ponytail: one file per key, no index/db — a discover run touches a few hundred keys at
    most, and `find data/cache -mtime +1 -delete` is enough eviction if it ever grows.
    """

    def __init__(self, root: Path, ttl_s: float = 6 * 3600):
        self.root = root
        self.ttl_s = ttl_s
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.root / f"{hashlib.sha256(key.encode()).hexdigest()}.json"

    def get(self, key: str) -> str | None:
        p = self._path(key)
        if not p.exists() or (time.time() - p.stat().st_mtime) > self.ttl_s:
            return None
        return json.loads(p.read_text())["body"]

    def set(self, key: str, body: str) -> None:
        self._path(key).write_text(json.dumps({"body": body}))


class Blocked(RuntimeError):
    """Raised when a source returns 429/403. Callers stop calling that source for the run."""


class Source(ABC):
    """One instance per company (or per query, for aggregators). `name` is the shared
    rate-limit/cache-invalidation key — e.g. all Greenhouse companies share one limiter slot
    so the host sees one polite stream of requests, not one per company."""

    name: str

    def __init__(self, http: httpx.Client, cache: ResponseCache, limiter: RateLimiter):
        self.http = http
        self.cache = cache
        self.limiter = limiter

    def _cached_request(self, method: str, url: str, cache_key: str, **kwargs: object) -> object:
        cached = self.cache.get(cache_key)
        if cached is not None:
            return json.loads(cached)
        self.limiter.wait(self.name)
        resp = self.http.request(method, url, **kwargs)
        if resp.status_code in (403, 429):
            raise Blocked(f"{self.name}: {resp.status_code} from {url}")
        resp.raise_for_status()
        self.cache.set(cache_key, resp.text)
        return resp.json()

    def get_json(self, url: str, *, params: dict | None = None, headers: dict | None = None) -> object:
        key = url + "?" + urlencode(sorted((params or {}).items()))
        return self._cached_request("GET", url, key, params=params, headers=headers)

    def post_json(self, url: str, body: dict) -> object:
        key = url + "|" + json.dumps(body, sort_keys=True)
        return self._cached_request("POST", url, key, json=body)

    @abstractmethod
    def fetch(self) -> list[RawPosting]: ...


_BLOCK_END_RE = re.compile(r"</(?:p|div|li|h[1-6]|tr)>|<br\s*/?>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")


def strip_html(raw: str | None) -> str:
    """HTML -> plain text. Postings from Greenhouse/Workday come double-entity-encoded
    (`&amp;lt;p&amp;gt;`), so real tags don't appear until *two* unescape passes — a single
    pass just turns them into single-encoded entities (`&lt;p&gt;`) that neither look like
    tags nor get resolved by the final unescape, which runs after tag-stripping and would
    otherwise leave literal "<p>" text behind. Two passes up front are a no-op on the
    already-plain HTML the other ATSs return."""
    if not raw:
        return ""
    text = html.unescape(html.unescape(raw))
    text = _BLOCK_END_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = (ln.strip() for ln in text.splitlines())
    return "\n".join(ln for ln in lines if ln)


_WORD_RE = re.compile(r"[a-z0-9]+")


def _norm(s: str | None) -> str:
    return " ".join(_WORD_RE.findall((s or "").lower()))


def dedupe_hash(company: str, title: str, location: str | None) -> str:
    """Fuzzy cross-source key: normalised (company, title, city). City is the part of
    `location` before the first comma so "Austin, TX" and "Austin, Texas, US" collide."""
    city = (location or "").split(",")[0]
    key = "|".join([_norm(company), _norm(title), _norm(city)])
    return hashlib.sha256(key.encode()).hexdigest()[:16]


ATS_HOSTS = {
    "greenhouse": "boards.greenhouse.io",
    "lever": "jobs.lever.co",
    "ashby": "jobs.ashbyhq.com",
    "smartrecruiters": "jobs.smartrecruiters.com",
    "workday": "myworkdayjobs.com",
    "workable": "apply.workable.com",
    "bamboohr": "bamboohr.com",
}
