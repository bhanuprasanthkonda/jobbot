"""H-1B LCA disclosure data fallback, used when levels.fyi has nothing. The DOL publishes a
quarterly xlsx of every Labor Condition Application filed - public, no auth. `update-lca`
downloads it once and keeps only rows for SOC codes this bot's roles care about, storing
median base pay by normalised (employer, job title) so lookups never touch the network.

Matching (`H1BLcaProvider`): both the posting title and every filed LCA title of the same
employer are mapped to a (levels.fyi job family, coarse level) pair after dropping the
team/location suffix; a posting only ever prices off filings of its own family, same level
first, any level (flagged "all levels") second. Never substring-matches titles - that let a
bare "engineer" filing price everything and missed real titles ("Senior Software Engineer,
Release Engineering" vs "software engineer ii"). Employers meet through `company_slug` (legal
suffixes, D/B/A tails stripped) plus a small explicit alias map (config/employer_aliases.yaml:
Instacart files as MAPLEBEAR INC.).

The DOL files are cumulative within a fiscal year (the Q3 file holds Oct 1 - Jun 30, the Q4 file
the whole year), so `parse_and_store` takes several files, dedupes cases by CASE_NUMBER, and
takes the median over every filing - not a median of per-file medians.

ponytail: the disclosure file is hundreds of MB; `download()` streams it straight to disk and
`parse_and_store()` reads it with openpyxl in read-only (streaming) mode, so memory use stays
flat regardless of file size. This session did not run a live download against the real DOL
URL (CLAUDE.md rule 6 - no reason to pull a few-hundred-MB file just to prove the parser
works); the parser is tested against a small saved fixture instead
(tests/fixtures/lca_sample.xlsx). Untested-live status noted in HANDOFF.md Known issues.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
import openpyxl
import yaml

from jobbot.config import CONFIG_DIR
from jobbot.filter import classify_seniority
from jobbot.salary import levelsfyi
from jobbot.salary.base import SalaryEstimate, company_slug, normalise_text

# DOL "LCA Disclosure Data" (https://www.dol.gov/agencies/eta/foreign-labor/performance) -
# one xlsx per fiscal quarter; the URL changes every quarter, so this is a default, not a
# pin. `jobbot salary update-lca --url ...` overrides it once a newer quarter is out.
DEFAULT_LCA_URL = "https://www.dol.gov/sites/dolgov/files/ETA/oflc/pdfs/LCA_Disclosure_Data_FY2025_Q4.xlsx"

# SOC codes for the roles this bot scores (config/buckets/software.yaml,
# config/buckets/supply_chain.yaml): software/data engineers + supply chain/ops. Prefix match
# so "15-1252" also catches a "15-1252.00"-style suffix some quarters use.
RELEVANT_SOC_PREFIXES = (
    "15-1252",  # Software Developers
    "15-1211",  # Computer Systems Analysts
    "15-1245",  # Database Architects/Administrators
    "15-1299",  # Computer Occupations, All Other (data engineer often lands here)
    "13-1081",  # Logisticians
    "13-1023",  # Purchasing Agents
    "11-3071",  # Transportation, Storage & Distribution Managers
    "13-1111",  # Management Analysts
)  # fmt: skip

HOURS_PER_YEAR = 2080
_WAGE_UNIT_MULTIPLIER = {"year": 1, "month": 12, "bi-weekly": 26, "week": 52, "hour": HOURS_PER_YEAR}

# DOL column names have shifted slightly release to release; try each alias in order.
_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "employer": ("EMPLOYER_NAME",),
    "title": ("JOB_TITLE",),
    "soc": ("SOC_CODE",),
    "wage_from": ("WAGE_RATE_OF_PAY_FROM_1", "WAGE_RATE_OF_PAY_FROM"),
    "wage_unit": ("WAGE_UNIT_OF_PAY_1", "WAGE_UNIT_OF_PAY"),
    "case": ("CASE_NUMBER",),  # optional: used to dedupe cases that appear in several files
}
_REQUIRED_COLUMNS = {"employer", "title", "soc", "wage_from", "wage_unit"}


def _find_columns(header: list[object]) -> dict[str, int]:
    upper = [str(h).strip().upper() if h is not None else "" for h in header]
    found: dict[str, int] = {}
    for key, aliases in _COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in upper:
                found[key] = upper.index(alias)
                break
    return found


def _annual_wage(rate_from: object, unit: object) -> int | None:
    if rate_from in (None, ""):
        return None
    mult = _WAGE_UNIT_MULTIPLIER.get(str(unit or "").strip().lower())
    if mult is None:
        return None
    try:
        return int(float(rate_from) * mult)
    except (TypeError, ValueError):
        return None


def download(url: str, dest: Path, *, http: httpx.Client | None = None) -> Path:
    """Streams the DOL disclosure xlsx to `dest` a chunk at a time - never held in memory."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    client = http or httpx.Client(timeout=120, follow_redirects=True)
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        with dest.open("wb") as f:
            for chunk in resp.iter_bytes(chunk_size=1 << 20):
                f.write(chunk)
    return dest


def _collect(
    xlsx_path: Path,
    wages_by_key: dict[tuple[str, str], list[int]],
    seen_cases: set[str],
) -> None:
    """Streams one file row by row (openpyxl read_only) into `wages_by_key`, keeping rows whose
    SOC code matches RELEVANT_SOC_PREFIXES. A CASE_NUMBER already in `seen_cases` (the same
    case in an earlier file - the DOL files overlap within a fiscal year) is skipped."""
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        rows = wb.worksheets[0].iter_rows(values_only=True)
        cols = _find_columns(list(next(rows)))
        missing = _REQUIRED_COLUMNS - cols.keys()
        if missing:
            raise ValueError(f"LCA file {xlsx_path.name} missing expected columns: {sorted(missing)}")
        case_col = cols.get("case")
        for row in rows:
            soc = str(row[cols["soc"]] or "")
            if not any(soc.startswith(p) for p in RELEVANT_SOC_PREFIXES):
                continue
            wage = _annual_wage(row[cols["wage_from"]], row[cols["wage_unit"]])
            if wage is None:
                continue
            employer = company_slug(str(row[cols["employer"]] or ""))
            title = normalise_text(str(row[cols["title"]] or ""))
            if not employer or not title:
                continue
            case = str(row[case_col] or "").strip() if case_col is not None else ""
            if case:
                if case in seen_cases:
                    continue
                seen_cases.add(case)
            wages_by_key.setdefault((employer, title), []).append(wage)
    finally:
        wb.close()


def parse_and_store(conn: sqlite3.Connection, xlsx_paths: Path | Iterable[Path]) -> int:
    """Rebuilds `lca_salaries` from exactly the given disclosure file(s): the median base wage
    per normalised (employer, job title) over *all* their filings (one pass, wages pooled across
    files - never a median of per-file medians). Everything is parsed before anything is
    written, so a bad file leaves the old table intact. Returns the number of (employer, title)
    keys written."""
    paths = [xlsx_paths] if isinstance(xlsx_paths, Path) else list(xlsx_paths)
    wages_by_key: dict[tuple[str, str], list[int]] = {}
    seen_cases: set[str] = set()
    for path in paths:
        _collect(path, wages_by_key, seen_cases)

    rows = []
    for (employer, title), wages in wages_by_key.items():
        wages.sort()
        rows.append((employer, title, wages[len(wages) // 2], len(wages)))
    conn.execute("BEGIN")
    conn.execute("DELETE FROM lca_salaries")
    conn.executemany(
        "INSERT INTO lca_salaries (employer_key, job_title_key, median_base, n, updated_at)"
        " VALUES (?, ?, ?, ?, datetime('now'))",
        rows,
    )
    conn.execute("COMMIT")
    return len(rows)


# --- matching ---------------------------------------------------------------------------------

ALIASES_PATH = CONFIG_DIR / "employer_aliases.yaml"
# Appended to a company slug when looking for its LCA employer key ("samsara" -> "samsaratechnologies"
# for SAMSARA TECHNOLOGIES INC) and, for the long ones, stripped from it ("Cisco Systems" -> "cisco").
# Always an exact key lookup, so a wrong guess finds nothing rather than a different company.
_APPEND_TAILS = ("technologies", "technology", "systems", "software", "usa", "us")
_STRIP_TAILS = _APPEND_TAILS[:4]
# Team/location suffix of a real posting title: "Senior Software Engineer, Toast Delivery
# Services", "Backend Engineer | Product - SF Only", "Engineer (Remote)", "Engineer - Payments".
_TITLE_SUFFIX_RE = re.compile(r"\s*(?:[,:|(]|\s[-\u2013\u2014]\s)")
# "Software Engineer III/IV/V/3/4/5" is a senior-level title even without the word "senior".
_SENIOR_NUMERAL_RE = re.compile(r"\b(?:engineer|developer|sde|swe)\s+(?:iii|iv|v|[3-5])\b")
_IC_NUMERAL_RE = re.compile(r"\b(?:engineer|developer|sde|swe)\s+(?:i|ii|[1-2])\b")


def strip_title_suffix(title: str) -> str:
    """ "Senior Software Engineer, Release Engineering" -> "Senior Software Engineer"."""
    return _TITLE_SUFFIX_RE.split(title, maxsplit=1)[0].strip()


def title_family(title: str) -> str | None:
    """levels.fyi job family of a title, from its part before the team/location suffix (falling
    back to the whole title when that part names no family, e.g. "Manager, Supply Chain"). None
    = no family = never matched: an unrecognised title must not price anything.
    ponytail: stored LCA titles are already punctuation-free (normalise_text), so their
    team suffix can't be cut - a filing like "product manager data platform" keeps both
    keywords. Ordered family keywords make that fail safe (no match), never cross families."""
    return levelsfyi.primary_family(strip_title_suffix(title)) or levelsfyi.primary_family(title)


def _level_of(seniority: str | None) -> str:
    if seniority in ("manager", "senior_manager", "director_plus"):
        return "mgmt"
    return "senior" if seniority == "senior_ic" else "ic"


# Families where "Manager" is the job, not a people-manager level ("Senior Product Manager").
_MANAGER_IS_THE_JOB = ("product-manager", "program-manager")


def title_level(title: str, seniority: str | None = None, family: str | None = None) -> str:
    """Coarse level: "ic" | "senior" | "mgmt". What the title itself says wins (classified with
    filter.classify_seniority, the same function that bucketed the posting, plus "Engineer
    III+"); only an unmarked title falls back to `seniority`, the posting's stored bucket -
    which the LLM extractor can set to "ic" for "Senior Backend Engineer". A filed LCA title
    has no stored bucket, so it is classified from its text alone."""
    head = strip_title_suffix(title).lower()
    if family in _MANAGER_IS_THE_JOB or "category manager" in head:
        head = head.replace("manager", "")
        seniority = "ic" if seniority == "manager" else seniority
    from_title = _level_of(classify_seniority(head))
    if from_title != "ic":
        return from_title
    if _SENIOR_NUMERAL_RE.search(head):
        return "senior"
    return "ic" if _IC_NUMERAL_RE.search(head) else _level_of(seniority)


def load_aliases(path: Path = ALIASES_PATH) -> dict[str, list[str]]:
    """{company slug: [LCA employer keys]} from config/employer_aliases.yaml. Both sides may be
    written as plain names ("Instacart: Maplebear Inc.") - they go through company_slug."""
    if not path.exists():
        return {}
    out: dict[str, list[str]] = {}
    for company, targets in (yaml.safe_load(path.read_text()) or {}).items():
        targets = [targets] if isinstance(targets, str) else list(targets or [])
        out[company_slug(str(company))] = [company_slug(str(t)) for t in targets]
    return out


def employer_keys(company: str, aliases: dict[str, list[str]] | None = None) -> list[str]:
    """Every `lca_salaries.employer_key` this company might be filed under, best first."""
    slug = company_slug(company)
    if not slug:
        return []
    bases = [slug] + [slug[: -len(t)] for t in _STRIP_TAILS if slug.endswith(t) and len(slug) > len(t)]
    keys: list[str] = []
    for b in bases:
        keys += [b, *(b + t for t in _APPEND_TAILS), *(aliases or {}).get(b, [])]
    return list(dict.fromkeys(keys))


def _weighted_median(rows: list[tuple[int, int]]) -> int:
    """Median over filings given only per-title (median, n): each title's median counted n
    times. Same "upper median" convention as the per-title medians (index n // 2)."""
    rows = sorted(rows)
    target, seen = sum(n for _, n in rows) // 2, 0
    for median, n in rows:
        seen += n
        if seen > target:
            return median
    return rows[-1][0]


def _money(n: int) -> str:
    return f"${n / 1000:.0f}k"


@dataclass
class LcaMatch:
    family: str
    level: str
    median: int
    n: int  # filings behind the median
    all_levels: bool  # no filing at the posting's level; priced off every level of the family
    titles: list[str]  # the filed titles that were pooled


class H1BLcaProvider:
    name = "H-1B LCA"

    def __init__(self, conn: sqlite3.Connection, aliases: dict[str, list[str]] | None = None):
        self.conn = conn
        self.aliases = load_aliases() if aliases is None else aliases

    def match(self, *, company: str, title: str, seniority: str | None = None) -> LcaMatch | None:
        """Same employer + same job family + same level -> median; else same employer + same
        family, any level -> median flagged `all_levels`; else None. Never crosses families."""
        family = title_family(title)
        keys = employer_keys(company, self.aliases)
        if family is None or not keys:
            return None
        level = title_level(title, seniority, family)
        rows = self.conn.execute(
            "SELECT job_title_key, median_base, n FROM lca_salaries WHERE employer_key IN"
            f" ({','.join('?' * len(keys))})",
            keys,
        ).fetchall()
        same_family = [(r, title_level(r["job_title_key"], None, family)) for r in rows]
        same_family = [(r, lvl) for r, lvl in same_family if title_family(r["job_title_key"]) == family]
        pool = [r for r, lvl in same_family if lvl == level]
        all_levels = not pool
        if all_levels and level != "mgmt":
            # Any individual-contributor level of the family, but never a manager's filing for
            # an IC posting - and a manager posting has no such fallback at all.
            pool = [r for r, lvl in same_family if lvl != "mgmt"]
        if not pool:
            return None
        return LcaMatch(
            family=family,
            level=level,
            median=_weighted_median([(r["median_base"], r["n"]) for r in pool]),
            n=sum(r["n"] for r in pool),
            all_levels=all_levels,
            titles=[r["job_title_key"] for r in pool],
        )

    def lookup(
        self, *, company: str, title: str, seniority: str | None = None, location: str | None = None
    ) -> SalaryEstimate | None:
        m = self.match(company=company, title=title, seniority=seniority)
        if m is None:
            return None
        scope = "same job family, all levels" if m.all_levels else "same job family and level"
        return SalaryEstimate(
            low=int(m.median * 0.9),
            high=int(m.median * 1.1),
            kind="base",
            source=self.name,
            url=None,
            fetched_at=datetime.now(UTC).isoformat(),
            note=f"H-1B median {_money(m.median)} from {m.n} filing{'s' * (m.n != 1)} ({scope})",
        )
