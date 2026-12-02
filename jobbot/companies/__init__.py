"""S8 company-first discovery: turn a company *name* into an ATS feed we can poll.

Two steps, both Tier 0 (no model): `seeds.py` fills `company_seeds` from public lists (H-1B
LCA filers, YC directory, levels.fyi, manual yaml, our own aggregator hits); this module
resolves each seed to (ats_type, ats_slug) by reading the company's careers page once and
probing each ATS's public board API with a few slug guesses, and records the answer in
`companies` - which `jobbot discover` then reads instead of a hand-kept list.

Rate limits (CLAUDE.md rule 6): one shared limiter at <=2 req/s across every host, exponential
backoff on 429/5xx, at most MAX_SLUGS_PER_ATS guesses per ATS per company.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml

from jobbot.discover.base import RateLimiter

ATS_ORDER = ("greenhouse", "lever", "ashby", "smartrecruiters", "workday", "workable", "bamboohr")
KNOWN_ATS = frozenset(ATS_ORDER)
MAX_SLUGS_PER_ATS = 3
RETRY_UNKNOWN_DAYS = 30
MAX_REQUESTS_PER_SECOND = 2

# --- slugs ---------------------------------------------------------------------------------

_SUFFIXES = (
    "inc", "incorporated", "llc", "l l c", "corp", "corporation", "co", "company", "ltd", "limited",
    "lp", "llp", "plc", "pllc", "group", "holdings", "labs", "technologies", "technology", "usa", "us",
)  # fmt: skip
_SUFFIX_RE = re.compile(r"\s+(?:" + "|".join(re.escape(s) for s in _SUFFIXES) + r")$")


def strip_suffixes(name: str) -> str:
    """ "Acme Technologies, Inc." -> "acme"; lowercase, punctuation dropped, legal/generic
    suffixes peeled off repeatedly (LCA names stack them: "X TECHNOLOGIES INC")."""
    base = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s-]", " ", name.lower())).strip()
    while True:
        stripped = _SUFFIX_RE.sub("", base)
        if stripped == base or not stripped:
            return base
        base = stripped


def domain_label(website: str | None) -> str | None:
    """ "https://www.stripe.com/x" -> "stripe"; None when there's no usable host."""
    if not website:
        return None
    host = urlparse(website if "//" in website else f"https://{website}").netloc.lower()
    host = host.split(":")[0].removeprefix("www.")
    labels = [p for p in host.split(".") if p]
    if len(labels) < 2:
        return None
    # acme.co.uk -> acme; acme.com -> acme
    label = labels[-3] if len(labels) >= 3 and len(labels[-2]) <= 3 else labels[-2]
    return label or None


def slug_candidates(name: str, website: str | None = None) -> list[str]:
    """Ordered, de-duplicated ATS slug guesses. The website's domain label first (when known
    it's right far more often than any name-derived guess), then the suffix-stripped name
    concatenated / hyphenated, then the raw lowercase name concatenated. Callers take the
    first MAX_SLUGS_PER_ATS."""
    stripped_words = strip_suffixes(name).replace("-", " ").split()
    raw_words = re.sub(r"[^a-z0-9\s]", "", name.lower()).split()
    candidates = [
        domain_label(website),
        "".join(stripped_words),
        "-".join(stripped_words),
        "".join(raw_words),
    ]
    out: list[str] = []
    for c in candidates:
        if c and c not in out:
            out.append(c)
    return out


# --- careers-page link detection ----------------------------------------------------------

# (ats, regex whose groups give the slug; workday gives (tenant, wd, site)). Order = ATS_ORDER.
_LINK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "greenhouse",
        re.compile(r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?:embed/job_board/?\?for=)?([A-Za-z0-9_-]+)"),
    ),
    ("lever", re.compile(r"jobs(?:\.eu)?\.lever\.co/([A-Za-z0-9_-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.-]+)")),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)")),
    (
        "workday",
        re.compile(r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)"),
    ),
    ("workable", re.compile(r"apply\.workable\.com/([a-z0-9-]+)")),
    ("bamboohr", re.compile(r"([a-z0-9-]+)\.bamboohr\.com/(?:careers|jobs)")),
]  # fmt: skip
_NOT_SLUGS = {"embed", "api", "v0", "v1", "wday", "en-US", "job", "jobs", "careers", "static", "www"}


def workday_slug(tenant: str, wd: str, site: str) -> str:
    """Workday needs a (tenant, pod, site) triple; `companies.ats_slug` holds it as one string
    "tenant.wd5/Site" so the table keeps a single slug column for every ATS."""
    return f"{tenant}.{wd}/{site}"


def parse_workday_slug(slug: str) -> tuple[str, str, str] | None:
    m = re.fullmatch(r"([a-z0-9-]+)\.(wd\d+)/([A-Za-z0-9_-]+)", slug)
    return (m.group(1), m.group(2), m.group(3)) if m else None


def find_ats_links(html: str) -> list[tuple[str, str]]:
    """Every (ats, slug) linked from a careers page, in ATS_ORDER then first-appearance
    order. Works on the raw HTML (hrefs, inline JS config, embed scripts) - no parser needed."""
    text = html.replace("\\/", "/")
    found: list[tuple[str, str]] = []
    for ats, pattern in _LINK_PATTERNS:
        for m in pattern.finditer(text):
            if ats == "workday":
                tenant, wd, site = m.groups()
                if site in _NOT_SLUGS:
                    continue
                slug = workday_slug(tenant, wd, site)
            else:
                slug = m.group(1)
                if slug in _NOT_SLUGS:
                    continue
            if (ats, slug) not in found:
                found.append((ats, slug))
    return found


# --- probing --------------------------------------------------------------------------------


class Transport:
    """One polite HTTP door for the resolver: shared <=2 req/s limiter, exponential backoff
    on 429/5xx (2s, 4s, 8s then give up on that URL), redirects followed. `request` returns
    None on a hard failure so callers treat it as "no answer", not as a miss."""

    def __init__(self, http: httpx.Client, limiter: RateLimiter | None = None, sleep=time.sleep):
        self.http = http
        self.limiter = limiter or RateLimiter(min_interval_s=1 / MAX_REQUESTS_PER_SECOND)
        self.sleep = sleep
        self.requests = 0

    def request(self, method: str, url: str, **kwargs) -> httpx.Response | None:
        for attempt in range(3):
            self.limiter.wait("resolve")
            self.requests += 1
            try:
                resp = self.http.request(method, url, follow_redirects=True, **kwargs)
            except httpx.HTTPError:
                return None
            if resp.status_code == 429 or resp.status_code >= 500:
                self.sleep(2 ** (attempt + 1))
                continue
            return resp
        return None


def _probe_spec(ats: str, slug: str) -> tuple[str, str, dict]:
    """(method, url, kwargs) that answers "does this slug exist on this ATS?"."""
    if ats == "greenhouse":
        return "GET", f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", {}
    if ats == "lever":
        return "GET", f"https://api.lever.co/v0/postings/{slug}", {"params": {"mode": "json", "limit": 1}}
    if ats == "ashby":
        return "GET", f"https://api.ashbyhq.com/posting-api/job-board/{slug}", {}
    if ats == "smartrecruiters":
        return (
            "GET",
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
            {"params": {"limit": 1}},
        )
    if ats == "workable":
        # confirmed live: 200 {"total":N,"results":[...]} for a real account, 404 otherwise
        return "POST", f"https://apply.workable.com/api/v3/accounts/{slug}/jobs", {"json": {"query": ""}}
    if ats == "bamboohr":
        return "GET", f"https://{slug}.bamboohr.com/careers/list", {"headers": {"Accept": "application/json"}}
    raise ValueError(ats)


def probe_hit(ats: str, slug: str, resp: httpx.Response) -> bool:
    if resp.status_code != 200:
        return False
    if ats in ("smartrecruiters", "workable"):
        # SmartRecruiters answers 200 for any company id; Workable answers 200 {"total": 0} for
        # dormant accounts (DoorDash, Rippling... all have one, live-checked) - a board with no
        # postings is no evidence the company hires there, so both need postings to count.
        try:
            body = resp.json()
            return (body.get("totalFound") or body.get("total") or 0) > 0
        except (ValueError, AttributeError):
            return False
    if ats == "bamboohr":  # unknown subdomains 302 to the marketing site (confirmed live)
        return resp.url.host == f"{slug}.bamboohr.com" and "json" in resp.headers.get("content-type", "")
    return True


@dataclass
class Resolution:
    ats_type: str  # KNOWN_ATS member or "unknown"
    ats_slug: str | None
    domain: str | None
    via: str  # "careers_page" | "probe:<ats>" | "none"


def _careers_page_hit(seed_website: str, transport: Transport) -> tuple[str, str] | None:
    """Fetches <site>/careers then <site>/jobs once each and returns the first ATS link found
    (also catching the common case where the page itself redirects onto the ATS host)."""
    base = seed_website if "//" in seed_website else f"https://{seed_website}"
    base = base.rstrip("/")
    for path in ("/careers", "/jobs"):
        resp = transport.request("GET", base + path)
        if resp is None or resp.status_code != 200:
            continue
        links = find_ats_links(str(resp.url)) or find_ats_links(resp.text)
        if links:
            return links[0]
    return None


def _verified(hit: tuple[str, str], transport: Transport) -> bool:
    """One probe against the API the adapter will actually call: a careers page can link a
    stale board (Rescale -> jobs.lever.co/rescale, gone) or a case/alias variant of the slug
    (jobs.ashbyhq.com/Jasper vs the posting-api's own slug) - seen in the first live batch.
    Workday links can't be probed without a site-specific POST; they're trusted as-is."""
    ats, slug = hit
    if ats == "workday":
        return True
    method, url, kwargs = _probe_spec(ats, slug)
    resp = transport.request(method, url, **kwargs)
    return resp is not None and probe_hit(ats, slug, resp)


def resolve(
    name: str,
    website: str | None,
    transport: Transport,
    *,
    ats_order: tuple[str, ...] = ATS_ORDER,
) -> Resolution:
    """Careers page first (the reliable signal), then slug probes per ATS in order. Workday is
    careers-page-only: its board API needs a (tenant, pod, site) triple that a name can't
    guess, and 5 pods x 3 slugs of blind POSTs per company would be most of the request
    budget for the lowest hit rate. ponytail: add pod/site guessing if Workday coverage
    from careers pages + harvested apply URLs turns out too thin."""
    domain = None
    if website:
        domain = (
            urlparse(website if "//" in website else f"https://{website}").netloc.lower().removeprefix("www.")
            or None
        )
        hit = _careers_page_hit(website, transport)
        if hit and _verified(hit, transport):
            return Resolution(hit[0], hit[1], domain, "careers_page")
    slugs = slug_candidates(name, website)[:MAX_SLUGS_PER_ATS]
    for ats in ats_order:
        if ats == "workday":
            continue
        for slug in slugs:
            method, url, kwargs = _probe_spec(ats, slug)
            resp = transport.request(method, url, **kwargs)
            if resp is not None and probe_hit(ats, slug, resp):
                return Resolution(ats, slug, domain, f"probe:{ats}")
    return Resolution("unknown", None, domain, "none")


# --- db -------------------------------------------------------------------------------------


def record(conn: sqlite3.Connection, name: str, res: Resolution, seed_source: str) -> None:
    retry = None if res.ats_type != "unknown" else f"+{RETRY_UNKNOWN_DAYS} days"
    conn.execute(
        "INSERT INTO companies (name, domain, ats_type, ats_slug, resolved_at, seed_source, retry_after)"
        " VALUES (?, ?, ?, ?, datetime('now'), ?, datetime('now', ?))"
        " ON CONFLICT(name) DO UPDATE SET domain = COALESCE(excluded.domain, domain),"
        " ats_type = excluded.ats_type, ats_slug = excluded.ats_slug, resolved_at = excluded.resolved_at,"
        " seed_source = excluded.seed_source, retry_after = excluded.retry_after",
        (name, res.domain, res.ats_type, res.ats_slug, seed_source, retry),
    )


def add_manual(conn: sqlite3.Connection, manual_path: Path, name: str, website: str | None) -> bool:
    """Append a company to config/companies_manual.yaml (one flow-style line, so the file's
    comments survive) and seed it at top priority. Shared by `jobbot companies add` and the
    dashboard's "Add a company" form. Returns False if the name was already listed."""
    from jobbot.companies import seeds

    text = manual_path.read_text() if manual_path.exists() else "companies:\n"
    entries = (yaml.safe_load(text) or {}).get("companies") or []
    new = not any((e if isinstance(e, str) else e.get("name")) == name for e in entries)
    if new:
        text = re.sub(r"^companies:\s*\[\]\s*$", "companies:", text, flags=re.M)  # empty list -> block form
        entry = {"name": name, **({"website": website} if website else {})}
        manual_path.write_text(
            text.rstrip()
            + "\n- "
            + yaml.safe_dump(entry, default_flow_style=True, width=10_000).strip()
            + "\n"
        )
    seeds.from_manual(conn, manual_path)
    return new


def is_blocklisted(name: str, blocklist: list[str]) -> bool:
    """sources.yaml `blocklist` entries match by case-insensitive prefix, so "Cognizant" covers
    "Cognizant Technology Solutions Us" and every other legal-entity spelling."""
    n = name.lower()
    return any(n.startswith(b.lower()) for b in blocklist)


def pending_seeds(
    conn: sqlite3.Connection, *, limit: int | None, source: str | None, blocklist: list[str]
) -> list[sqlite3.Row]:
    """Seeds without a live `companies` answer: never resolved, or 'unknown' past its
    retry_after. One row per name (highest-priority seed source wins), ordered by seed-source
    priority then rank (H-1B filings / YC team size) so the biggest engineer-hirers go first."""
    rows = conn.execute(
        "SELECT s.name, s.website, s.hint_source, s.rank FROM company_seeds s"
        " LEFT JOIN companies c ON c.name = s.name"
        " WHERE (c.name IS NULL OR (c.ats_type = 'unknown' AND c.retry_after <= datetime('now')))"
        + (" AND s.hint_source = ?" if source else "")
        + " ORDER BY CASE s.hint_source WHEN 'manual' THEN 0 WHEN 'postings' THEN 1 WHEN 'yc' THEN 2"
        "   WHEN 'h1b' THEN 3 ELSE 4 END, s.rank DESC, s.name",
        (source,) if source else (),
    ).fetchall()
    seen: set[str] = set()
    out = []
    for r in rows:
        if r["name"] in seen or is_blocklisted(r["name"], blocklist):
            continue
        seen.add(r["name"])
        out.append(r)
        if limit is not None and len(out) >= limit:
            break
    return out


def pick_round_robin(
    conn: sqlite3.Connection, limit: int, enabled: dict[str, bool] | None = None
) -> list[sqlite3.Row]:
    """Resolved, unblocked companies for this discover run: never-fetched first, then the
    least-recently fetched, `limit` at a time - so with N companies and a run every 3h each
    is polled about every N/limit runs (400/run, ~1,000 companies -> every ~9h)."""
    ats = [a for a in ATS_ORDER if enabled is None or enabled.get(a, True)]
    if not ats:
        return []
    return conn.execute(
        "SELECT name, domain, ats_type, ats_slug FROM companies"
        f" WHERE blocked = 0 AND ats_type IN ({','.join('?' * len(ats))})"
        " ORDER BY last_fetched_at IS NOT NULL, last_fetched_at, name LIMIT ?",
        [*ats, limit],
    ).fetchall()


def mark_fetched(conn: sqlite3.Connection, name: str) -> None:
    conn.execute("UPDATE companies SET last_fetched_at = datetime('now') WHERE name = ?", (name,))


def stats(conn: sqlite3.Connection) -> dict:
    seeds = dict(
        conn.execute("SELECT hint_source, COUNT(*) FROM company_seeds GROUP BY 1 ORDER BY 2 DESC").fetchall()
    )
    by_ats = dict(
        conn.execute("SELECT ats_type, COUNT(*) FROM companies GROUP BY 1 ORDER BY 2 DESC").fetchall()
    )
    distinct_seeds = conn.execute("SELECT COUNT(DISTINCT name) FROM company_seeds").fetchone()[0]
    unresolved = conn.execute(
        "SELECT COUNT(DISTINCT s.name) FROM company_seeds s"
        " LEFT JOIN companies c ON c.name = s.name WHERE c.name IS NULL"
    ).fetchone()[0]
    last = conn.execute("SELECT MAX(resolved_at) FROM companies").fetchone()[0]
    return {
        "seeds_by_source": seeds,
        "distinct_seeds": distinct_seeds,
        "resolved_by_ats": {a: n for a, n in by_ats.items() if a in KNOWN_ATS},
        "resolved": sum(n for a, n in by_ats.items() if a in KNOWN_ATS),
        "unknown": by_ats.get("unknown", 0),
        "unresolved_seeds": unresolved,
        "last_resolved": last,
    }
