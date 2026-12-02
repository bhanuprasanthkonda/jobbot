"""Wires adapters + filter + dedupe + db together for `jobbot discover`. Nothing here talks
to a model — this whole stage is Tier 0."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx

from jobbot import companies as companies_
from jobbot import db
from jobbot import filter as filter_
from jobbot.config import CompanyCfg, CriteriaConfig, SourcesConfig, save_sources_config
from jobbot.discover import browser as browser_
from jobbot.discover import indeed, linkedin
from jobbot.discover.adzuna import AdzunaSource
from jobbot.discover.ashby import AshbySource
from jobbot.discover.bamboohr import BambooHRSource
from jobbot.discover.base import Blocked, RateLimiter, RawPosting, ResponseCache, Source, dedupe_hash
from jobbot.discover.greenhouse import GreenhouseSource
from jobbot.discover.jsearch import JSearchSource, QuotaExceeded
from jobbot.discover.lever import LeverSource
from jobbot.discover.smartrecruiters import SmartRecruitersSource
from jobbot.discover.workable import WorkableSource
from jobbot.discover.workday import WorkdaySource
from jobbot.notify import notify

ATS_SOURCE_CLASSES: dict[str, type[Source]] = {
    "greenhouse": GreenhouseSource,
    "lever": LeverSource,
    "ashby": AshbySource,
    "smartrecruiters": SmartRecruitersSource,
    "workday": WorkdaySource,
    "workable": WorkableSource,
    "bamboohr": BambooHRSource,
}

# API keys each aggregator needs in the profile's .env; missing -> that source is skipped
# with a log line instead of a stream of 401s.
AGGREGATOR_KEYS = {"adzuna": ("ADZUNA_APP_ID", "ADZUNA_APP_KEY"), "jsearch": ("RAPIDAPI_KEY",)}


def _on(enabled: dict[str, bool] | None, name: str, default: bool = True) -> bool:
    """settings.sources switch (S8). `enabled=None` (tests calling the pipeline directly)
    keeps the pre-S8 behaviour: `default` decides."""
    return default if enabled is None else enabled.get(name, default)


USER_AGENT = "jobbot/0.1 (personal job-search bot; contact via profile owner)"


def build_http_client(timeout: float = 20.0) -> httpx.Client:
    return httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT})


def company_slug(company: CompanyCfg) -> str | None:
    """The `companies.ats_slug` form of a CompanyCfg - the inverse of company_cfg_from_row."""
    if company.ats == "workday" and company.tenant and company.wd and company.site:
        return companies_.workday_slug(company.tenant, company.wd, company.site)
    return company.slug or company.id or company.tenant


def company_cfg_from_row(row: sqlite3.Row) -> CompanyCfg | None:
    """`companies` table row -> the CompanyCfg the ATS adapters take. None for a row whose slug
    doesn't parse (a Workday entry without the tenant.wd/site triple)."""
    ats, slug = row["ats_type"], row["ats_slug"]
    if not slug:
        return None
    if ats == "workday":
        parts = companies_.parse_workday_slug(slug)
        if parts is None:
            return None
        return CompanyCfg(name=row["name"], ats=ats, tenant=parts[0], wd=parts[1], site=parts[2])
    if ats == "smartrecruiters":
        return CompanyCfg(name=row["name"], ats=ats, id=slug)
    return CompanyCfg(name=row["name"], ats=ats, slug=slug)


def select_companies(
    conn: sqlite3.Connection,
    sources_cfg: SourcesConfig,
    *,
    max_companies: int,
    enabled: dict[str, bool] | None,
) -> list[CompanyCfg]:
    """This run's company list (S8): sources.yaml `companies:` overrides always (they're the
    hand-pinned few), then the resolved `companies` table round-robin up to `max_companies`
    (companies_.pick_round_robin). sources.yaml `blocklist` and a row's `blocked` flag win."""
    out: list[CompanyCfg] = []
    seen: set[str] = set()
    for c in sources_cfg.companies:
        seen.add(c.name)
        if not c.blocked and not companies_.is_blocklisted(c.name, sources_cfg.blocklist):
            out.append(c)
    for row in companies_.pick_round_robin(conn, max_companies, enabled):
        if row["name"] in seen or companies_.is_blocklisted(row["name"], sources_cfg.blocklist):
            continue
        cfg = company_cfg_from_row(row)
        if cfg is not None:
            out.append(cfg)
    return out


def build_company_sources(
    company_list: list[CompanyCfg],
    http: httpx.Client,
    cache: ResponseCache,
    limiter: RateLimiter,
    only: str | None,
    enabled: dict[str, bool] | None = None,
    queries: list[str] | None = None,
) -> list[tuple[CompanyCfg, Source]]:
    out = []
    for company in company_list:
        if only is not None and company.ats != only:
            continue
        if not _on(enabled, company.ats):
            continue
        if company.ats == "workday":
            source: Source = WorkdaySource(company, http, cache, limiter, queries)
        else:
            source = ATS_SOURCE_CLASSES[company.ats](company, http, cache, limiter)
        out.append((company, source))
    return out


def build_aggregator_sources(
    sources_cfg: SourcesConfig,
    queries: list[str],
    env: dict[str, str],
    http: httpx.Client,
    cache: ResponseCache,
    limiter: RateLimiter,
    cache_dir: Path,
    only: str | None,
    enabled: dict[str, bool] | None = None,
    errors: list[str] | None = None,
) -> list[Source]:
    out: list[Source] = []
    for name in ("adzuna", "jsearch"):
        if only in (None, name) and name in sources_cfg.aggregators and _on(enabled, name):
            missing = [k for k in AGGREGATOR_KEYS[name] if not env.get(k)]
            if missing and errors is not None:
                errors.append(f"{name}: skipped, {'/'.join(missing)} not set in the profile's .env")
    adzuna = sources_cfg.aggregators.get("adzuna")
    has_adzuna_keys = all(env.get(k) for k in AGGREGATOR_KEYS["adzuna"])
    if adzuna and _on(enabled, "adzuna") and only in (None, "adzuna") and has_adzuna_keys:
        for q in queries:
            out.append(
                AdzunaSource(
                    q,
                    env.get("ADZUNA_APP_ID", ""),
                    env.get("ADZUNA_APP_KEY", ""),
                    http,
                    cache,
                    limiter,
                    country=adzuna.country,
                    salary_min=adzuna.salary_min,
                )
            )
    jsearch = sources_cfg.aggregators.get("jsearch")
    if jsearch and _on(enabled, "jsearch") and only in (None, "jsearch") and env.get("RAPIDAPI_KEY"):
        for q in queries:
            out.append(
                JSearchSource(
                    q,
                    env.get("RAPIDAPI_KEY", ""),
                    http,
                    cache,
                    limiter,
                    max_requests_per_day=jsearch.max_requests_per_day or 6,
                    quota_dir=cache_dir,
                )
            )
    return out


@dataclass
class DiscoveryStats:
    fetched: int = 0
    inserted: int = 0
    updated: int = 0
    filtered: int = 0
    rejected: int = 0
    skipped_duplicate: int = 0
    closed: int = 0
    salary_backfilled: int = 0
    errors: list[str] = field(default_factory=list)


# Statuses a posting can sit in while it's still "open" (i.e. its absence from a source's
# feed is meaningful). rejected_filter/skipped/closed postings are already resolved, so a
# source no longer listing them isn't news.
OPEN_STATUSES = ("filtered", "queued", "below_threshold", "score_failed")
MISSED_RUNS_TO_CLOSE = 3


def _age_out_missing(
    conn: sqlite3.Connection,
    seen_by_source: dict[str, set[str]],
    companies_by_source: dict[str, set[str]] | None = None,
) -> int:
    """For every source actually queried this run, bump `missed_runs` on postings that source
    didn't return and close the ones that have now missed 3 runs in a row. A source is only
    in `seen_by_source` if at least one fetch for it succeeded this run (see run_discovery) -
    a fully-blocked or errored source contributes no key, so nothing gets aged out on a run
    where we simply couldn't reach it. For ATS sources `companies_by_source[source]` names the
    companies fetched this run and scopes the bump to their postings: with the S8 round-robin
    a company that simply wasn't this run's turn hasn't gone anywhere."""
    status_ph = ",".join("?" * len(OPEN_STATUSES))
    closed = 0
    for source_name, ids in seen_by_source.items():
        id_clause, id_params = "", []
        if ids:
            id_clause = f" AND external_id NOT IN ({','.join('?' * len(ids))})"
            id_params = list(ids)
        names = (companies_by_source or {}).get(source_name)
        company_clause, company_params = "", []
        if names is not None:
            company_clause = f" AND company IN ({','.join('?' * len(names))})"
            company_params = list(names)
        conn.execute(
            f"UPDATE postings SET missed_runs = missed_runs + 1"
            f" WHERE source = ? AND status IN ({status_ph}){id_clause}{company_clause}",
            [source_name, *OPEN_STATUSES, *id_params, *company_params],
        )
        cur = conn.execute(
            f"UPDATE postings SET status = 'closed'"
            f" WHERE source = ? AND missed_runs >= ? AND status IN ({status_ph}){company_clause}",
            [source_name, MISSED_RUNS_TO_CLOSE, *OPEN_STATUSES, *company_params],
        )
        closed += cur.rowcount if cur.rowcount > 0 else 0
    return closed


def _store_posting(
    conn: sqlite3.Connection, posting: RawPosting, criteria: CriteriaConfig, stats: DiscoveryStats
) -> None:
    h = dedupe_hash(posting.company, posting.title, posting.location)
    fields = {f: getattr(posting, f) for f in db.POSTING_FIELDS}
    posting_id, is_new = db.upsert_posting(
        conn, source=posting.source, external_id=posting.external_id, dedupe_hash=h, fields=fields
    )
    stats.inserted += is_new
    stats.updated += not is_new

    row = conn.execute(
        "SELECT status, salary_min, salary_max FROM postings WHERE id = ?", (posting_id,)
    ).fetchone()
    if row["status"] != "new":
        # Already walked past filter in an earlier run; discovery only refreshes fields, never
        # re-runs exclusion logic (that could flip an already-queued posting's status under
        # someone's feet). But `description` above was just refreshed unconditionally, and a
        # posting's pay range is sometimes added to (or only visible in) a later re-fetch of
        # the same source; if salary is still unknown, it costs nothing to try Tier 0 again on
        # the text we just stored, without touching status/reason/function/seniority.
        if row["salary_min"] is None and row["salary_max"] is None:
            salary = filter_.parse_salary(posting.description) or filter_.parse_salary(posting.title)
            if salary:
                conn.execute(
                    "UPDATE postings SET salary_min=?, salary_max=?, salary_currency=? WHERE id=?",
                    (salary[0], salary[1], salary[2], posting_id),
                )
                stats.salary_backfilled += 1
        return

    if is_new:
        lost = db.resolve_cross_source_dupe(
            conn,
            posting_id=posting_id,
            dedupe_hash=h,
            source=posting.source,
            external_id=posting.external_id,
            ats_type=posting.ats_type,
        )
        if lost:
            stats.skipped_duplicate += 1
            return

    result = filter_.filter_posting(posting, criteria)
    conn.execute(
        "UPDATE postings SET status=?, reason=?, function=?, seniority=?, remote=?,"
        " salary_min=?, salary_max=?, salary_currency=?, near_home=? WHERE id=?",
        (
            result.status,
            result.reason,
            result.function,
            result.seniority,
            result.remote,
            result.salary_min,
            result.salary_max,
            result.salary_currency,
            result.near_home,
            posting_id,
        ),
    )
    stats.filtered += result.status == "filtered"
    stats.rejected += result.status == "rejected_filter"


_BROWSER_ADAPTERS = {"linkedin": linkedin, "indeed": indeed}


def _register_resolved_companies(
    sources_cfg: SourcesConfig, browser_postings: list[RawPosting]
) -> list[CompanyCfg]:
    """Registers the company behind a LinkedIn/Indeed hit whose apply_url resolves to a
    known ATS's own board host (browser_.resolve_ats), so the normal ATS adapter below fetches
    its full text this same run ("the description is fetched from the company
    site when the posting links out")."""
    added: list[CompanyCfg] = []
    known = {c.name for c in sources_cfg.companies}
    for posting in browser_postings:
        if posting.company in known:
            continue
        hit = browser_.resolve_ats(posting.apply_url)
        if hit is None:
            continue
        ats, slug = hit
        slug_field = "id" if ats == "smartrecruiters" else "slug"
        company = CompanyCfg(name=posting.company, ats=ats, **{slug_field: slug})
        sources_cfg.companies.append(company)
        known.add(posting.company)
        added.append(company)
    return added


def run_browser_discovery(
    *,
    criteria: CriteriaConfig,
    sources_cfg: SourcesConfig,
    profile_data_dir: Path,
    only_source: str | None,
    enabled: dict[str, bool] | None = None,
) -> tuple[list[RawPosting], list[str]]:
    """Fetches LinkedIn/Indeed search results (S4, read-only — CLAUDE.md hard rule 3). Gated
    per-source by the settings.sources switch (S8; off by default: when the
    caller passes no switch map, `sources.yaml browser_sources.<name>.enabled` decides, which
    is what the pre-S8 tests drive), a `min_interval_hours` gap
    and a 24h anti-ban block, both persisted in `<profile>/data/browser_state.json` so they
    hold across separate `jobbot discover`/`jobbot run` invocations, not just within one run.
    A source with no saved login cookies is skipped with a clear log line (never guesses a
    login) — `jobbot browser login` is what fixes that, run by the human, never by this bot."""
    postings: list[RawPosting] = []
    errors: list[str] = []
    candidates = []
    for name in _BROWSER_ADAPTERS:
        if only_source not in (None, name):
            continue
        legacy_default = bool(sources_cfg.browser_sources.get(name, {}).get("enabled"))
        if _on(enabled, name, legacy_default):
            candidates.append(name)
        elif enabled is not None:
            errors.append(f"{name}: disabled")
    if not candidates:
        return postings, errors

    state = browser_.load_state(profile_data_dir)
    due_sources = []
    for name in candidates:
        if browser_.is_blocked(state, name):
            errors.append(f"{name}: blocked until {state[name]['blocked_until']} ({state[name]['reason']})")
            continue
        interval = sources_cfg.browser_sources.get(name, {}).get(
            "min_interval_hours", browser_.MIN_INTERVAL_HOURS
        )
        if browser_.due(state, name, interval):
            due_sources.append(name)
    if not due_sources:
        return postings, errors

    from playwright.sync_api import sync_playwright

    browser_dir = profile_data_dir / "browser"
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(str(browser_dir), headless=True)
        try:
            for name in due_sources:
                mod = _BROWSER_ADAPTERS[name]
                if not browser_.cookies_for_domain(context, mod.DOMAIN):
                    errors.append(
                        f"{name}: not logged in (no {mod.DOMAIN} cookies) — "
                        f"run `jobbot browser login --source {name}`, skipping"
                    )
                    continue
                try:
                    postings.extend(mod.fetch(context, criteria.queries))
                    browser_.mark_run(state, name)
                except browser_.BrowserBlocked as e:
                    browser_.block(state, name, str(e))
                    errors.append(str(e))
                    notify("jobbot", f"{name} blocked 24h: {e}")
        finally:
            context.close()
    browser_.save_state(profile_data_dir, state)
    return postings, errors


def run_discovery(
    conn: sqlite3.Connection,
    *,
    criteria: CriteriaConfig,
    sources_cfg: SourcesConfig,
    env: dict[str, str],
    cache_dir: Path,
    only_source: str | None = None,
    dry_run: bool = False,
    browser_data_dir: Path | None = None,
    enabled: dict[str, bool] | None = None,
    max_companies: int = 400,
) -> DiscoveryStats:
    stats = DiscoveryStats()
    cache = ResponseCache(cache_dir)
    limiter = RateLimiter()
    blocked_sources: set[str] = set()
    seen_by_source: dict[str, set[str]] = {}
    companies_by_source: dict[str, set[str]] = {}

    browser_postings: list[RawPosting] = []
    if browser_data_dir is not None:
        browser_postings, browser_errors = run_browser_discovery(
            criteria=criteria,
            sources_cfg=sources_cfg,
            profile_data_dir=browser_data_dir,
            only_source=only_source,
            enabled=enabled,
        )
        stats.errors.extend(browser_errors)
        if _register_resolved_companies(sources_cfg, browser_postings):
            save_sources_config(sources_cfg)

    with build_http_client() as http:
        company_list = select_companies(conn, sources_cfg, max_companies=max_companies, enabled=enabled)
        company_sources = build_company_sources(
            company_list, http, cache, limiter, only_source, enabled, criteria.queries
        )
        agg_sources = build_aggregator_sources(
            sources_cfg, criteria.queries, env, http, cache, limiter, cache_dir, only_source,
            enabled, stats.errors,
        )  # fmt: skip
        for ats in ATS_SOURCE_CLASSES:
            if enabled is not None and not enabled.get(ats, True) and only_source in (None, ats):
                stats.errors.append(f"{ats}: disabled")

        conn.execute("BEGIN")
        try:
            for company, source in company_sources:
                if source.name in blocked_sources:
                    continue
                try:
                    postings = source.fetch()
                except Blocked as e:
                    blocked_sources.add(source.name)
                    stats.errors.append(str(e))
                    continue
                except (httpx.HTTPError, ValueError) as e:
                    stats.errors.append(f"{company.name} ({source.name}): {type(e).__name__}: {e}")
                    continue
                stats.fetched += len(postings)
                seen = seen_by_source.setdefault(source.name, set())
                companies_by_source.setdefault(source.name, set()).add(company.name)
                for posting in postings:
                    seen.add(posting.external_id)
                    _store_posting(conn, posting, criteria, stats)
                if postings and postings[0].apply_url:
                    domain = urlparse(postings[0].apply_url).netloc or None
                    db.upsert_company(
                        conn,
                        name=company.name,
                        domain=domain,
                        ats_type=company.ats,
                        ats_slug=company_slug(company),
                    )
                companies_.mark_fetched(conn, company.name)

            for source in agg_sources:
                if source.name in blocked_sources:
                    continue
                try:
                    postings = source.fetch()
                except (Blocked, QuotaExceeded) as e:
                    blocked_sources.add(source.name)
                    stats.errors.append(str(e))
                    continue
                except (httpx.HTTPError, ValueError) as e:
                    stats.errors.append(f"{source.name}: {type(e).__name__}: {e}")
                    continue
                stats.fetched += len(postings)
                seen = seen_by_source.setdefault(source.name, set())
                for posting in postings:
                    seen.add(posting.external_id)
                    _store_posting(conn, posting, criteria, stats)

            if browser_postings:
                stats.fetched += len(browser_postings)
                for posting in browser_postings:
                    seen_by_source.setdefault(posting.source, set()).add(posting.external_id)
                    _store_posting(conn, posting, criteria, stats)

            stats.closed = _age_out_missing(conn, seen_by_source, companies_by_source)
        finally:
            conn.execute("ROLLBACK" if dry_run else "COMMIT")

    return stats
