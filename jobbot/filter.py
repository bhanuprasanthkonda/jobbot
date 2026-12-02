"""Tier 0 normalise + filter: pure code, no LLM. Salary/location/function/seniority
classification and the hard excludes from the profile's criteria. Anything failing
a hard criterion gets status=rejected_filter (with a reason) and is never sent to a model."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Literal

from pydantic import BaseModel

from jobbot.config import CriteriaConfig, load_bucket_keywords
from jobbot.discover.base import RawPosting

# --- salary ------------------------------------------------------------------------------
_NUM = r"(\d[\d,]*(?:\.\d+)?)\s*([kKmM])?"
_RANGE_RE = re.compile(rf"\$?\s*{_NUM}\s*(?:-|–|—|to)\s*\$?\s*{_NUM}")
_SINGLE_RE = re.compile(rf"\$\s*{_NUM}")
_HOURLY_RE = re.compile(r"/\s*hr\b|/\s*hour\b|per\s+hour\b|hourly", re.I)
HOURS_PER_YEAR = 2080
# An individual IC/manager base salary this high is implausible for the roles this bot
# targets — real matches this big are almost always something else entirely (a project
# budget: "$150K to $1M+", funding raised, revenue, ...), not compensation.
PLAUSIBLE_CEILING_USD = 1_000_000
# a yearly figure under this is not a salary: "$275B in annual spend" parses as $275
PLAUSIBLE_FLOOR_USD = 10_000
# a lone $ amount next to these words is a benefit, not pay
_NOT_PAY_RE = re.compile(
    r"\bhra\b|stipend|reimburs|coverage|lifetime|401\(?k|allowance|per month|/month|/mo\b",
    re.I,
)


def _num(raw: str, suffix: str | None) -> float:
    n = float(raw.replace(",", ""))
    if suffix and suffix.lower() == "k":
        return n * 1_000
    if suffix and suffix.lower() == "m":
        return n * 1_000_000
    return n


def parse_salary(text: str) -> tuple[int, int, str] | None:
    """Parses ranges like $120K-$150K, 120,000 - 150,000, or $45/hr -> (min, max, "USD"),
    annualising hourly rates.

    ponytail: regex heuristic, not an NLP parser — a bare digit range with no `$` and no
    hourly cue can be a false positive (e.g. "50-100 employees"); the >=1000 floor below
    catches most of those. Revisit if real postings start slipping through wrong.
    """
    if not text:
        return None
    # every range, then every single $ amount; the first plausible one wins, so a company
    # metric earlier in the text ("$275B in spend") doesn't hide the real pay line
    candidates = [(m, True) for m in _RANGE_RE.finditer(text)] + [
        (m, False) for m in _SINGLE_RE.finditer(text)
    ]
    rejected: list[range] = []  # spans of ranges already judged implausible
    for m, is_range in candidates:
        if not is_range and any(m.start() in r for r in rejected):
            continue  # "$150K" inside a rejected "$150K to $1M" project budget
        if is_range:
            lo, hi = _num(m.group(1), m.group(2)), _num(m.group(3), m.group(4))
            has_dollar = "$" in m.group(0)
        else:
            if _NOT_PAY_RE.search(text[max(0, m.start() - 40) : m.end() + 25]):
                continue  # "Fertility HRA (up to $10,000 per year)"
            lo = hi = _num(m.group(1), m.group(2))
            has_dollar = True  # _SINGLE_RE requires a literal $
        span = text[max(0, m.start() - 20) : m.end() + 20]
        if lo > hi:
            lo, hi = hi, lo
        if _HOURLY_RE.search(span):
            lo, hi = lo * HOURS_PER_YEAR, hi * HOURS_PER_YEAR
        elif not has_dollar and hi < 1000:
            rejected.append(range(m.start(), m.end()))
            continue  # bare digit range, no $ and no hourly cue - too likely a false positive
        if PLAUSIBLE_FLOOR_USD <= hi < PLAUSIBLE_CEILING_USD:
            return int(lo), int(hi), "USD"
        if is_range:
            rejected.append(range(m.start(), m.end()))
    return None


# --- age -----------------------------------------------------------------------------------
def parse_posted_at(raw: str | None) -> date | None:
    """Best-effort parse of the posted_at shapes the discovery adapters hand back: an ISO
    date/datetime string (optionally Z-suffixed), or an epoch timestamp in seconds or
    milliseconds as a numeric string (Lever's createdAt). Anything else -> None (never
    excludes on an age we can't determine)."""
    if not raw:
        return None
    raw = raw.strip()
    if raw.isdigit():
        ts = int(raw)
        if ts > 10**12:  # milliseconds
            ts //= 1000
        try:
            return datetime.fromtimestamp(ts, tz=UTC).date()
        except (OverflowError, OSError, ValueError):
            return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None


def posting_age_days(posted_at: str | None, today: date | None = None) -> int | None:
    parsed = parse_posted_at(posted_at)
    if parsed is None:
        return None
    return ((today or date.today()) - parsed).days


# --- location ------------------------------------------------------------------------------
_US_STATE_RE = re.compile(r",\s*([A-Z]{2})\b")
US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA",
    "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT",
    "VA", "WA", "WV", "WI", "WY", "DC",
}  # fmt: skip
NON_US_MARKERS = {
    "india", "united kingdom", "uk", "canada", "germany", "ireland", "poland", "philippines",
    "singapore", "australia", "mexico", "brazil", "london", "toronto", "bangalore", "dublin",
    "berlin", "paris", "tokyo", "mumbai", "hyderabad", "manila",
}  # fmt: skip


def classify_location(location: str | None, remote_flag: bool | None) -> tuple[bool | None, bool]:
    """(remote, is_us_or_unknown). Unknown location is never excluded — same "flag, don't
    exclude" spirit as salary. ponytail: state-abbreviation + deny-list heuristic, not a
    geocoder; good enough for US company job boards, revisit if it misfires often."""
    text = (location or "").strip()
    lower = text.lower()
    remote = bool(remote_flag) or "remote" in lower
    m = _US_STATE_RE.search(text)
    if m and m.group(1) in US_STATES:
        return remote, True
    if "united states" in lower or lower.endswith(("usa", ", us")) or lower == "us":
        return remote, True
    if any(marker in lower for marker in NON_US_MARKERS):
        return remote, False
    return remote, True


def compute_near_home(
    location: str | None, remote: bool | None, metros: list[str], home_base: str = ""
) -> bool:
    """Rough "near home base" flag for on-site/hybrid postings: same state as home_base
    ("City, ST") or the city (text before the first comma) is one of the configured metros.
    ponytail: string match, no geocoding API — good enough to sort the queue, not to compute a
    commute distance."""
    if remote:
        return False  # fully remote: distance doesn't apply
    text = location or ""
    state = home_base.rsplit(",", 1)[1].strip() if "," in home_base else ""
    if state and re.search(rf",\s*{re.escape(state)}\b", text, re.I):
        return True
    city = text.split(",")[0].strip().lower()
    return city in {m.strip().lower() for m in metros}


# --- function / seniority --------------------------------------------------------------------
def _has_word(keyword: str, text: str) -> bool:
    """Whole-word/phrase match: "iot" must not hit "patriot", "sde" must not hit "upsides"."""
    return re.search(rf"(?<!\w){re.escape(keyword.lower())}(?!\w)", text) is not None


def classify_function(
    title: str, description: str, functions: dict[str, list[str]], titles: list[str] | None = None
) -> str | None:
    """Bucket keywords (from criteria.functions -> config/buckets/*.yaml) win first, title
    then description. A description match needs two different keywords of one bucket: a
    single hit is usually the company's boilerplate ("we build IoT ..." on a sales posting).
    If nothing matches but the title is one of criteria.titles verbatim (a stronger,
    profile-authored signal), fall back to the first configured bucket."""
    title_l = title.lower()
    for bucket, keywords in functions.items():
        if any(_has_word(kw, title_l) for kw in keywords):
            return bucket
    haystack = description[:1500].lower()
    for bucket, keywords in functions.items():
        if sum(_has_word(kw, haystack) for kw in keywords) >= 2:
            return bucket
    if titles and functions and any(t.lower() in title_l for t in titles):
        return next(iter(functions))
    return None


_DIRECTOR_PLUS = ["director", "vp", "vice president", "svp", "evp", "head of", "chief"]
_SENIOR_MANAGER = ["senior manager", "sr. manager", "sr manager"]
_MANAGER = ["manager", "team lead"]
_SENIOR_IC = ["senior", "sr", "lead", "principal", "staff"]

# Title-band hard excludes (Tier 0): too senior or too junior for
# the roles this bot targets, regardless of function/bucket match. Independent of
# criteria.seniority.min/max (years), which score.py uses against the LLM-extracted
# years_required instead — a title alone doesn't say how many years a role wants.
_TOO_SENIOR_KEYWORDS = [
    "staff", "principal", "distinguished", "director", "vp", "vice president", "svp", "evp", "head of",
    "chief",
]  # fmt: skip
_TOO_JUNIOR_KEYWORDS = [
    "intern", "internship", "new grad", "new graduate", "entry level", "entry-level", "junior", "associate",
]  # fmt: skip
_TOO_JUNIOR_NUMERAL_RE = re.compile(r"\b(?:engineer|developer|sde)\s*(I|1)\b", re.I)


def _matches_any(text: str, keywords: list[str]) -> bool:
    # \b boundaries so "vp" doesn't need a trailing space to match "VP," and "lead" doesn't
    # false-positive inside "leadership".
    return any(re.search(rf"\b{re.escape(kw)}\b", text) for kw in keywords)


def classify_seniority(title: str) -> str:
    t = title.lower()
    if _matches_any(t, _DIRECTOR_PLUS):
        return "director_plus"
    if _matches_any(t, _SENIOR_MANAGER):
        return "senior_manager"
    if _matches_any(t, _MANAGER):
        return "manager"
    if _matches_any(t, _SENIOR_IC):
        return "senior_ic"
    return "ic"


def excluded_seniority_reason(title: str) -> str | None:
    """Title-band hard exclude: Staff/Principal/Distinguished/Director/VP (too senior) and
    Intern/New Grad/Junior/Associate/"Engineer I" (too junior). None if the title is fine."""
    t = title.lower()
    if _matches_any(t, _TOO_SENIOR_KEYWORDS):
        return "seniority_too_senior"
    if _matches_any(t, _TOO_JUNIOR_KEYWORDS) or _TOO_JUNIOR_NUMERAL_RE.search(title):
        return "seniority_too_junior"
    return None


# --- excludes ------------------------------------------------------------------------------
# ponytail: a fixed list, not config — these names don't change often; move to criteria.yaml
# if the exclude list needs per-profile tuning.
STAFFING_AGENCY_KEYWORDS = [
    "staffing", "recruiting agency", "talent agency", "workforce solutions",
    "robert half", "aerotek", "adecco", "randstad", "manpowergroup", "manpower",
    "kelly services", "teksystems", "insight global", "cielo", "kforce",
    "actalent", "apex systems", "collabera", "volt workforce", "yoh inc",
]  # fmt: skip
CLEARANCE_KEYWORDS = [
    "security clearance", "secret clearance", "top secret", "ts/sci", "polygraph",
    "obtain a clearance", "active clearance", "dod clearance", "must be able to obtain",
]  # fmt: skip
# Design decision: "Filter drops postings that say no sponsorship / US citizens only".
NO_SPONSORSHIP_KEYWORDS = [
    "no sponsorship", "not provide sponsorship", "does not provide sponsorship", "unable to sponsor",
    "will not sponsor", "cannot sponsor", "without sponsorship", "not sponsor visa",
    "no visa sponsorship", "sponsorship is not available", "sponsorship not available",
    "does not sponsor", "us citizens only", "u.s. citizens only", "citizens only",
    "must be a us citizen", "must be a u.s. citizen", "green card holders only",
]  # fmt: skip
_CONTRACT_MONTHS_RE = re.compile(r"(\d{1,2})\s*[- ]month\s*(?:contract|assignment)", re.I)


def _is_staffing_agency(company: str, text: str) -> bool:
    haystack = f"{company}\n{text}".lower()
    return any(kw in haystack for kw in STAFFING_AGENCY_KEYWORDS)


def _mentions_clearance(text: str) -> bool:
    lower = text.lower()
    return any(kw in lower for kw in CLEARANCE_KEYWORDS)


def _mentions_no_sponsorship(text: str) -> bool:
    lower = text.lower()
    return any(kw in lower for kw in NO_SPONSORSHIP_KEYWORDS)


def _contract_months(text: str) -> int | None:
    m = _CONTRACT_MONTHS_RE.search(text)
    return int(m.group(1)) if m else None


# --- entry point ------------------------------------------------------------------------------
class FilterResult(BaseModel):
    status: Literal["rejected_filter", "filtered"]
    reason: str | None = None
    salary_min: int | None = None
    salary_max: int | None = None
    salary_currency: str | None = None
    remote: bool | None = None
    function: str | None = None
    seniority: str | None = None
    near_home: bool = False


def filter_posting(posting: RawPosting, criteria: CriteriaConfig) -> FilterResult:
    text = f"{posting.title}\n{posting.description}"
    remote, is_us = classify_location(posting.location, posting.remote)
    seniority = classify_seniority(posting.title)
    near_home = compute_near_home(
        posting.location, remote, criteria.location.metros, criteria.location.home_base
    )

    def rejected(reason: str) -> FilterResult:
        return FilterResult(
            status="rejected_filter", reason=reason, remote=remote, seniority=seniority, near_home=near_home
        )

    if not is_us:
        return rejected("location_not_us")
    seniority_reason = excluded_seniority_reason(posting.title)
    if seniority_reason:
        return rejected(seniority_reason)
    age = posting_age_days(posting.posted_at)
    if age is not None and age > criteria.max_age_days:
        return rejected("too_old")
    if criteria.exclude.companies and posting.company in criteria.exclude.companies:
        return rejected("excluded_company")
    if criteria.exclude.industries and any(
        ind.lower() in text.lower() for ind in criteria.exclude.industries
    ):
        return rejected("excluded_industry")
    if _is_staffing_agency(posting.company, text):
        return rejected("staffing_agency")
    if criteria.exclude.clearance and _mentions_clearance(text):
        return rejected("security_clearance")
    if criteria.exclude.no_sponsorship and _mentions_no_sponsorship(text):
        return rejected("no_sponsorship")
    if criteria.exclude.other and any(kw.lower() in text.lower() for kw in criteria.exclude.other):
        return rejected("excluded_other")
    months = _contract_months(text)
    if months is not None and months < criteria.exclude.contract:
        return rejected(f"contract_{months}mo")

    functions = load_bucket_keywords_safe(criteria.functions)
    function = classify_function(posting.title, posting.description, functions, criteria.titles)
    if function is None:
        return rejected("function_not_matched")

    salary = parse_salary(posting.description) or parse_salary(posting.title)
    salary_min = posting.salary_min if posting.salary_min is not None else (salary[0] if salary else None)
    salary_max = posting.salary_max if posting.salary_max is not None else (salary[1] if salary else None)
    salary_currency = posting.salary_currency or (salary[2] if salary else None)
    if salary_max is not None and salary_max < criteria.salary_floor:
        return FilterResult(
            status="rejected_filter",
            reason="salary_below_min",
            salary_min=salary_min,
            salary_max=salary_max,
            salary_currency=salary_currency,
            remote=remote,
            function=function,
            seniority=seniority,
            near_home=near_home,
        )
    if salary_max is None and not criteria.keep_if_salary_unknown:
        return rejected("salary_unknown")

    return FilterResult(
        status="filtered",
        salary_min=salary_min,
        salary_max=salary_max,
        salary_currency=salary_currency,
        remote=remote,
        function=function,
        seniority=seniority,
        near_home=near_home,
    )


def load_bucket_keywords_safe(function_names: list[str]) -> dict[str, list[str]]:
    """Thin wrapper so a profile with no bucket file configured (bad criteria.yaml) rejects
    every posting with a clear reason instead of crashing the whole discover run."""
    try:
        return load_bucket_keywords(function_names)
    except KeyError:
        return {}
