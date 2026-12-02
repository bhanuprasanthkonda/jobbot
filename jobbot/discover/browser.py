"""Shared primitives for the read-only LinkedIn/Indeed browser adapters (S4).
Discovery only — never clicks Apply/Easy Apply (CLAUDE.md hard rule 3).

- A persistent Playwright profile the human logs into once (`jobbot browser login`); this
  module never enters credentials, it only reads whatever cookies that session left behind.
- `browser_state.json` (one per profile, under `data/`) persists two things across separate
  `jobbot discover`/`jobbot run` invocations: the last-run timestamp per source (>= 3h gate)
  and a 24h anti-ban block when a captcha/429/"unusual activity"/login-redirect is seen.
- `resolve_ats` turns a LinkedIn/Indeed hit's apply_url into a company entry the normal ATS
  adapters can then fetch full text from, when the URL is on a known ATS's own board host.
"""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from jobbot.discover.base import ATS_HOSTS, RawPosting

MIN_INTERVAL_HOURS = 3
BLOCK_HOURS = 24
MAX_PAGES = 3
SECONDS_PER_QUERY = 90.0

# Substrings looked for in the lower-cased page text/URL after every navigation. Not
# exhaustive — a heuristic guard, not a captcha solver: the point is to back off for 24h and
# tell a human, never to try to get past it.
BLOCK_MARKERS = (
    "captcha",
    "unusual activity",
    "unusual login activity",
    "verify you're a human",
    "let's confirm you're human",
    "automated behavior",
)
LOGIN_REDIRECT_MARKERS = ("/checkpoint/", "/authwall", "/uas/login", "/account/login", "/login?")


class BrowserBlocked(RuntimeError):
    """Captcha / 429 / "unusual activity" / login redirect. Caller disables the source for
    24h (persisted) and fires a macOS notification (CLAUDE.md rule 6)."""


# --- persisted per-source state (last run + anti-ban block) ------------------------------


def _state_path(profile_data_dir: Path) -> Path:
    return profile_data_dir / "browser_state.json"


def load_state(profile_data_dir: Path) -> dict:
    p = _state_path(profile_data_dir)
    if not p.exists():
        return {}
    return json.loads(p.read_text())


def save_state(profile_data_dir: Path, state: dict) -> None:
    _state_path(profile_data_dir).parent.mkdir(parents=True, exist_ok=True)
    _state_path(profile_data_dir).write_text(json.dumps(state, indent=2))


def is_blocked(state: dict, source: str) -> bool:
    until = state.get(source, {}).get("blocked_until")
    return bool(until) and datetime.fromisoformat(until) > datetime.now(UTC)


def block(state: dict, source: str, reason: str, hours: float = BLOCK_HOURS) -> dict:
    until = datetime.now(UTC) + timedelta(hours=hours)
    state[source] = {**state.get(source, {}), "blocked_until": until.isoformat(), "reason": reason}
    return state


def due(state: dict, source: str, min_interval_hours: float = MIN_INTERVAL_HOURS) -> bool:
    last = state.get(source, {}).get("last_run")
    if not last:
        return True
    return datetime.fromisoformat(last) <= datetime.now(UTC) - timedelta(hours=min_interval_hours)


def mark_run(state: dict, source: str) -> dict:
    state.setdefault(source, {})["last_run"] = datetime.now(UTC).isoformat()
    return state


# --- cookie presence (doctor + "am I logged in yet" gate) --------------------------------


def cookies_for_domain(context, domain: str) -> list[dict]:
    """Cookies for `domain` on an already-open Playwright context."""
    return [c for c in context.cookies() if domain in (c.get("domain") or "")]


def check_login(browser_dir: Path, domain: str) -> bool:
    """True if the persistent profile at `browser_dir` has at least one cookie for `domain`.
    Launches a throwaway headless context just to read cookies — never navigates, never
    enters credentials. Used by `jobbot doctor`, which has no context of its own open."""
    if not browser_dir.is_dir():
        return False
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(str(browser_dir), headless=True)
            try:
                cookies = cookies_for_domain(context, domain)
            finally:
                context.close()
    except Exception:  # noqa: BLE001 - doctor/discovery report, never crash on this
        return False
    return bool(cookies)


# --- anti-ban guard + human-paced scrolling -----------------------------------------------


def detect_block(page, response=None) -> str | None:
    """A short reason string if this navigation looks like a captcha/429/"unusual
    activity"/login-redirect page, else None."""
    if response is not None and getattr(response, "status", None) in (429, 999):
        return f"http {response.status}"
    url = (page.url or "").lower()
    for marker in LOGIN_REDIRECT_MARKERS:
        if marker in url:
            return "login redirect"
    try:
        content = page.content().lower()
    except Exception:  # noqa: BLE001
        content = ""
    for marker in BLOCK_MARKERS:
        if marker in content:
            return f"marker: {marker}"
    return None


def scroll_human(page, steps: int = 4, sleep: Callable[[float], None] = time.sleep) -> None:
    """A few small scrolls with randomized pauses — not instant, not a fixed cadence."""
    for _ in range(steps):
        page.mouse.wheel(0, 600)
        sleep(random.uniform(0.3, 0.8))


def find_external_link(card, own_domain: str) -> str | None:
    """First link on a search-result card that doesn't point back at the source's own site —
    the closest a search-results page gets to an "external apply url" without opening the
    job's detail page (which the ~90s/query, 3-page budget doesn't allow)."""
    for a in card.query_selector_all("a[href]"):
        href = a.get_attribute("href") or ""
        host = urlparse(href).netloc.lower()
        if host and own_domain not in host:
            return href
    return None


def run_browser_search(
    context,
    source: str,
    queries: list[str],
    search_url: Callable[[str, int], str],
    extract: Callable[[object], list[RawPosting]],
    *,
    max_pages: int = MAX_PAGES,
    seconds_per_query: float = SECONDS_PER_QUERY,
    sleep: Callable[[float], None] = time.sleep,
) -> list[RawPosting]:
    """Drives one source's search over `queries`: open results, scroll at human pace,
    extract, up to `max_pages` per query, ~`seconds_per_query` between queries. Raises
    `BrowserBlocked` the moment any page looks like a captcha/429/unusual-activity/login
    redirect — the caller disables the source for 24h and moves on to the others."""
    postings: list[RawPosting] = []
    for i, query in enumerate(queries):
        page = context.new_page()
        try:
            for page_num in range(max_pages):
                response = page.goto(search_url(query, page_num), wait_until="domcontentloaded")
                reason = detect_block(page, response)
                if reason:
                    raise BrowserBlocked(f"{source}: {reason}")
                scroll_human(page, sleep=sleep)
                found = extract(page)
                if not found:
                    break
                postings.extend(found)
        finally:
            page.close()
        if i < len(queries) - 1:
            sleep(seconds_per_query)
    return postings


# --- resolving a hit to a known ATS's own board host --------------------------------------


def resolve_ats(apply_url: str | None) -> tuple[str, str] | None:
    """(ats_type, slug) when `apply_url` sits on a known ATS's own public board host (e.g.
    boards.greenhouse.io/<slug>/jobs/<id>) — the first path segment is the slug for
    Greenhouse/Lever/Ashby/SmartRecruiters (same shape `jobbot sources probe` already uses).

    ponytail: two cases deliberately unresolved rather than guessed — a posting embedded on
    the employer's own domain (jobs.acme.com/...?gh_jid=...) has no slug in the URL to
    recover, and Workday needs a (tenant, wd-pod, site) triple a single URL can't reliably
    give. Both just stay an unresolved LinkedIn/Indeed hit (apply_url kept, no ATS
    enrichment) — add real Workday-host parsing if it turns out to matter in practice."""
    if not apply_url:
        return None
    parsed = urlparse(apply_url)
    host = parsed.netloc.lower()
    segments = [s for s in parsed.path.split("/") if s]
    if not segments:
        return None
    for ats, marker in ATS_HOSTS.items():
        if ats == "workday" or marker not in host:
            continue
        if ats == "bamboohr":  # {slug}.bamboohr.com/careers/<id>; www. is the vendor's own site
            sub = host.split(".")[0]
            return None if sub in ("www", "bamboohr") else (ats, sub)
        return ats, segments[0]
    return None
