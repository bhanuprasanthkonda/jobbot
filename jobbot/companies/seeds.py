"""Seed sources for `jobbot companies build`. Each writes (name, website?, hint_source, rank)
rows into `company_seeds` and returns how many it wrote. All Tier 0, all polite: the two
network sources are one GET each, cached on disk for 90 days.

Live-checked while building S8 (2026-09-14):
- levels.fyi's /companies page is a Next.js shell whose embedded __NEXT_DATA__ carries only
  the ~24 "popular companies"; the full directory loads via search JS, and the sitemap its
  robots.txt points crawlers at is 80 x 26 MB of ~130k worldwide entries. One GET for the
  popular list is the honest, cheap version; H-1B carries the real volume (spec: "if
  blocked, skip; H-1B covers most of it").
- The YC directory behind ycombinator.com/companies is an Algolia index with a page-embedded
  key; yc-oss.github.io/api/companies/all.json is the maintained public mirror of the same
  data (name, website, batch, status, regions, team_size), one 10 MB GET.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
import openpyxl
import yaml

from jobbot.companies import Resolution, record
from jobbot.discover.browser import resolve_ats
from jobbot.salary.h1b import _find_columns

CACHE_TTL_S = 90 * 24 * 3600
YC_URL = "https://yc-oss.github.io/api/companies/all.json"
LEVELS_URL = "https://www.levels.fyi/companies"
# computer occupations (software/data engineers, analysts, architects) + data scientists
SOFTWARE_SOC_PREFIXES = ("15-1", "15-2051")
MIN_H1B_FILINGS = 3

_LEGAL_RE = re.compile(
    r"[,.]?\s+(?:inc|incorporated|llc|l\.l\.c\.|corp|corporation|co|company|ltd|limited|lp|l\.p\.|llp|plc|pllc|pc)\.?$",
    re.I,
)
_ACRONYM_RE = re.compile(r"^[A-Z0-9&]{2,5}$")


def clean_name(raw: str) -> str:
    """ "AMAZON.COM SERVICES LLC" -> "Amazon.com Services"; "GOOGLE LLC" -> "Google". LCA
    names are shouted and stack legal suffixes; strip them, then title-case unless the
    result is a short acronym ("IBM", "AT&T")."""
    name = re.sub(r"\s+", " ", raw).strip()
    while True:
        stripped = _LEGAL_RE.sub("", name).strip(" ,.")
        if stripped == name or not stripped:
            break
        name = stripped
    if name.isupper() and not _ACRONYM_RE.match(name):
        # ponytail: an all-caps multi-word name gets every word capitalised ("AT&T SERVICES" ->
        # "At&t Services"); slugs are case-insensitive so only the display name suffers.
        name = re.sub(r"\.Com\b", ".com", " ".join(w.capitalize() for w in name.split()))
    return name


def _upsert(conn: sqlite3.Connection, name: str, website: str | None, source: str, rank: int = 0) -> None:
    conn.execute(
        "INSERT INTO company_seeds (name, website, hint_source, rank) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(name, hint_source) DO UPDATE SET website = COALESCE(excluded.website, website),"
        " rank = MAX(rank, excluded.rank)",
        (name, website, source, rank),
    )


def _cached_get(url: str, cache_file: Path, http: httpx.Client) -> str | None:
    """One GET, body cached on disk for CACHE_TTL_S. None on any non-200 (blocked -> skip)."""
    if cache_file.exists() and time.time() - cache_file.stat().st_mtime < CACHE_TTL_S:
        return cache_file.read_text()
    resp = http.get(url, follow_redirects=True)
    if resp.status_code != 200:
        return None
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(resp.text)
    return resp.text


# --- a. H-1B LCA ------------------------------------------------------------------------------


def h1b_employers(
    xlsx_path: Path, soc_prefixes: list[str] | tuple[str, ...] = SOFTWARE_SOC_PREFIXES
) -> dict[str, int]:
    """{clean employer name: LCA filings} for the given SOC code prefixes (a profile's
    criteria.yaml `seed_soc_prefixes`), streamed from the DOL disclosure file `jobbot salary
    update-lca` already downloaded (same openpyxl read-only pass jobbot.salary.h1b uses; a few
    minutes for ~80 MB, once a quarter)."""
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    counts: dict[str, int] = {}
    try:
        rows = wb.worksheets[0].iter_rows(values_only=True)
        cols = _find_columns(list(next(rows)))
        for row in rows:
            soc = str(row[cols["soc"]] or "")
            if not soc.startswith(tuple(soc_prefixes)):
                continue
            name = clean_name(str(row[cols["employer"]] or ""))
            if name:
                counts[name] = counts.get(name, 0) + 1
    finally:
        wb.close()
    return counts


def from_h1b(
    conn: sqlite3.Connection,
    xlsx_path: Path,
    soc_prefixes: list[str] | tuple[str, ...] = SOFTWARE_SOC_PREFIXES,
    min_filings: int = MIN_H1B_FILINGS,
) -> int:
    n = 0
    for name, count in h1b_employers(xlsx_path, soc_prefixes).items():
        if count >= min_filings:
            _upsert(conn, name, None, "h1b", count)
            n += 1
    return n


# --- b. levels.fyi -----------------------------------------------------------------------------


def from_levelsfyi(conn: sqlite3.Connection, cache_dir: Path, http: httpx.Client) -> int:
    body = _cached_get(LEVELS_URL, cache_dir / "levelsfyi_companies.html", http)
    if body is None:
        return 0
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', body, re.S)
    if not m:
        return 0
    props = json.loads(m.group(1)).get("props", {}).get("pageProps", {})
    n = 0
    for c in props.get("popularCompanies", []):
        name = c.get("value") or c.get("name")
        if name:
            _upsert(conn, name, None, "levelsfyi")
            n += 1
    return n


# --- c. Y Combinator ---------------------------------------------------------------------------


def from_yc(conn: sqlite3.Connection, cache_dir: Path, http: httpx.Client, min_team: int = 10) -> int:
    body = _cached_get(YC_URL, cache_dir / "yc_companies.json", http)
    if body is None:
        return 0
    n = 0
    for c in json.loads(body):
        if c.get("status") not in ("Active", "Public"):
            continue
        if "United States of America" not in (c.get("regions") or []):
            continue
        team = c.get("team_size") or 0
        if not (c.get("isHiring") or team >= min_team):
            continue
        _upsert(conn, c["name"], c.get("website") or None, "yc", team)
        n += 1
    return n


# --- d. manual yaml ----------------------------------------------------------------------------


def from_manual(conn: sqlite3.Connection, path: Path) -> int:
    """config/companies_manual.yaml: `companies: [{name, website?}, ...]` (or bare strings)."""
    if not path.exists():
        return 0
    data = yaml.safe_load(path.read_text()) or {}
    n = 0
    for entry in data.get("companies") or []:
        if isinstance(entry, str):
            entry = {"name": entry}
        if entry.get("name"):
            _upsert(conn, entry["name"], entry.get("website"), "manual", 1_000_000)
            n += 1
    return n


# --- e. harvested from aggregator postings ----------------------------------------------------

_JOB_BOARD_HOSTS = (
    "linkedin.com", "indeed.com", "glassdoor.com", "adzuna.com", "ziprecruiter.com", "monster.com",
    "dice.com", "simplyhired.com", "jobs2careers.com", "talent.com", "lensa.com", "bebee.com",
)  # fmt: skip


def from_postings(conn: sqlite3.Connection) -> int:
    """Every Adzuna/JSearch hit whose apply_url leaves the job-board world. An apply_url on a
    known ATS board host names the (ats, slug) outright, so that company is recorded as
    resolved on the spot (no probing); one on the company's own domain becomes a seed with
    that website (a careers-page lookup away). Job-board redirect hosts carry no company
    signal and are skipped."""
    rows = conn.execute(
        "SELECT DISTINCT company, apply_url FROM postings WHERE source IN ('adzuna', 'jsearch')"
        " AND company IS NOT NULL AND apply_url IS NOT NULL"
    ).fetchall()
    n = 0
    for r in rows:
        host = urlparse(r["apply_url"]).netloc.lower().removeprefix("www.")
        if not host or any(host == h or host.endswith("." + h) for h in _JOB_BOARD_HOSTS):
            continue
        name = r["company"].strip()
        hit = resolve_ats(r["apply_url"])
        if hit:
            _upsert(conn, name, None, "postings", 1)
            record(conn, name, Resolution(hit[0], hit[1], None, "apply_url"), "postings")
        else:
            _upsert(conn, name, host, "postings", 0)
        n += 1
    return n
