from datetime import UTC, date, datetime

import pytest

from jobbot.config import CriteriaConfig, load_bucket_keywords
from jobbot.discover.base import RawPosting
from jobbot.filter import (
    classify_function,
    classify_location,
    classify_seniority,
    compute_near_home,
    excluded_seniority_reason,
    filter_posting,
    parse_posted_at,
    parse_salary,
    posting_age_days,
)

# --- salary parsing ------------------------------------------------------------------------
SALARY_CASES = [
    ("$120,000 - $150,000", 120_000, 150_000),
    ("$120,000-$150,000", 120_000, 150_000),
    ("$120K–$150K", 120_000, 150_000),
    ("$120K-$150K", 120_000, 150_000),
    ("120,000 - 150,000", 120_000, 150_000),
    ("Salary: 120000 to 150000", 120_000, 150_000),
    ("$150K-$120K", 120_000, 150_000),  # reversed range still normalises lo<hi
    ("$130,000", 130_000, 130_000),
    ("$95K", 95_000, 95_000),
    ("Compensation $45/hr", 45 * 2080, 45 * 2080),
    ("$40 - $50 per hour", 40 * 2080, 50 * 2080),
    ("$45.50/hr", int(45.50 * 2080), int(45.50 * 2080)),
    ("Pay range $22-$28 hourly", 22 * 2080, 28 * 2080),
    ("$20.05 to $22.96 per hour", int(20.05 * 2080), int(22.96 * 2080)),
]


@pytest.mark.parametrize("text,lo,hi", SALARY_CASES)
def test_parse_salary_ranges(text, lo, hi):
    result = parse_salary(text)
    assert result == (lo, hi, "USD")


def test_parse_salary_no_match_on_plain_text():
    assert parse_salary("") is None
    assert parse_salary("We are a fast-growing startup") is None
    assert parse_salary("Team of 50 - 100 employees") is None


def test_parse_salary_small_dollar_amount_still_parses():
    # a lone $ amount is unambiguous even if small; the >=1000 floor only guards bare
    # digit *ranges* with no currency/hourly signal
    assert parse_salary("Series A, raised $12K") == (12_000, 12_000, "USD")


def test_parse_salary_rejects_implausibly_large_funding_amount():
    # $12M parses correctly as a number, but it's way past any individual base salary -
    # the plausibility ceiling rejects it rather than reporting a nonsense "salary"
    assert parse_salary("Series B, raised $12M") is None


def test_parse_salary_rejects_implausibly_large_project_budget():
    # real posting text: a project-budget mention, not compensation - must not be reported
    # as a $1-$150,000 "salary" (seen in production before the plausibility ceiling was added)
    text = "Manage project budgets ranging from $150K to $1M+, tracking burn rates."
    assert parse_salary(text) is None


# --- age -----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-08-01", date(2026, 8, 1)),
        ("2026-08-01T00:00:00Z", date(2026, 8, 1)),
        ("2026-08-01T00:00:00+00:00", date(2026, 8, 1)),
        (str(int(datetime(2026, 8, 1, tzinfo=UTC).timestamp()) * 1000), date(2026, 8, 1)),  # lever epoch-ms
        (None, None),
        ("", None),
        ("not a date", None),
    ],
)
def test_parse_posted_at(raw, expected):
    assert parse_posted_at(raw) == expected


def test_posting_age_days():
    assert posting_age_days("2026-08-01", today=date(2026, 9, 14)) == 44
    assert posting_age_days(None, today=date(2026, 9, 14)) is None


# --- location --------------------------------------------------------------------------------
LOCATION_CASES = [
    ("Austin, TX", None, False, True),
    ("New York, NY, United States", None, False, True),
    ("Remote", None, True, True),
    ("Remote - US", True, True, True),
    ("San Francisco, CA (Remote)", None, True, True),
    ("London, United Kingdom", None, False, False),
    ("Toronto, Canada", None, False, False),
    ("Bangalore, India", None, False, False),
    ("Dublin, Ireland", None, False, False),
    (None, None, False, True),  # unknown location: never excluded
    ("", None, False, True),
]


@pytest.mark.parametrize("location,remote_flag,exp_remote,exp_is_us", LOCATION_CASES)
def test_classify_location(location, remote_flag, exp_remote, exp_is_us):
    remote, is_us = classify_location(location, remote_flag)
    assert remote == exp_remote
    assert is_us == exp_is_us


# --- near_home -----------------------------------------------------------------------------
METROS = ["Springfield", "Shelbyville", "Capital City"]
HOME = "Springfield, IL"


@pytest.mark.parametrize(
    "location,remote,expected",
    [
        ("Springfield, IL", False, True),
        ("Peoria, IL", None, True),  # any ", IL" counts (home_base state), not just the metro list
        ("Shelbyville, KY", False, True),  # a configured metro, other state
        ("Austin, TX", False, False),
        ("Springfield, IL", True, False),  # marked remote: distance doesn't apply
        ("Illinois Ave, Austin, TX", False, False),
        (None, False, False),
        ("Remote", True, False),
    ],
)
def test_compute_near_home(location, remote, expected):
    assert compute_near_home(location, remote, METROS, HOME) is expected
    assert compute_near_home("Peoria, IL", False, []) is False  # no home_base: no state match


# --- function / seniority ---------------------------------------------------------------------
FUNCTIONS = {
    "planning": ["demand planner", "supply planner", "supply chain planner", "S&OP", "IBP"],
    "procurement": ["procurement", "sourcing", "category manager"],
    "logistics": ["logistics", "distribution center", "warehouse operations"],
}


@pytest.mark.parametrize(
    "title,description,expected",
    [
        ("Senior Demand Planner", "", "planning"),
        ("Supply Chain Planner II", "", "planning"),
        ("Strategic Sourcing Manager", "", "procurement"),
        ("Logistics Operations Lead", "", "logistics"),
        ("Random Title", "", None),
        ("Regional Manager", "responsible for procurement and sourcing decisions", "procurement"),
    ],
)
def test_classify_function(title, description, expected):
    assert classify_function(title, description, FUNCTIONS) == expected


def test_classify_function_falls_back_to_titles_list_when_no_keyword_hits():
    # "Regional Ops Lead" matches none of FUNCTIONS' keywords, but is in the profile's
    # explicit titles list -> assigned to the first configured bucket rather than dropped
    result = classify_function("Regional Ops Lead", "", FUNCTIONS, titles=["Regional Ops Lead"])
    assert result == "planning"


def test_classify_function_no_titles_fallback_still_returns_none():
    assert classify_function("Regional Ops Lead", "", FUNCTIONS, titles=["Something Else"]) is None


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Demand Planner", "ic"),
        ("Senior Demand Planner", "senior_ic"),
        ("Supply Chain Manager", "manager"),
        ("Senior Manager, Procurement", "senior_manager"),
        ("Director of Supply Chain", "director_plus"),
        ("VP, Global Logistics", "director_plus"),
        ("Staff Planner", "senior_ic"),
    ],
)
def test_classify_seniority(title, expected):
    assert classify_seniority(title) == expected


# --- excluded_seniority_reason (Tier-0 hard title-band exclude) --------------------------------
@pytest.mark.parametrize(
    "title,expected",
    [
        ("Staff Software Engineer", "seniority_too_senior"),
        ("Principal Backend Engineer", "seniority_too_senior"),
        ("Distinguished Engineer", "seniority_too_senior"),
        ("Director of Engineering", "seniority_too_senior"),
        ("VP of Engineering", "seniority_too_senior"),
        ("Vice President, Platform", "seniority_too_senior"),
        ("Intern, Software Engineering", "seniority_too_junior"),
        ("Summer Internship - Backend", "seniority_too_junior"),
        ("New Grad Software Engineer", "seniority_too_junior"),
        ("Entry Level Python Developer", "seniority_too_junior"),
        ("Junior Backend Engineer", "seniority_too_junior"),
        ("Associate Software Engineer", "seniority_too_junior"),
        ("Software Engineer I", "seniority_too_junior"),
        ("SDE I", "seniority_too_junior"),
        ("Software Engineer", None),
        ("Senior Software Engineer", None),
        ("Software Engineer II", None),
        ("Software Development Engineer II", None),
        ("Backend Engineer", None),
        ("Lead Backend Engineer", None),  # "lead" alone isn't in the reject list
    ],
)
def test_excluded_seniority_reason(title, expected):
    assert excluded_seniority_reason(title) == expected


# --- bucket loading ------------------------------------------------------------------------
def test_load_bucket_keywords_picks_software_file():
    kw = load_bucket_keywords(["backend", "full_stack", "data_engineering", "cloud_platform"])
    assert set(kw) == {"backend", "full_stack", "data_engineering", "cloud_platform"}
    assert any("python developer" in v for v in kw["backend"])


def test_load_bucket_keywords_picks_supply_chain_file():
    kw = load_bucket_keywords(["planning", "procurement", "logistics"])
    assert set(kw) == {"planning", "procurement", "logistics"}
    assert "demand planner" in kw["planning"]


def test_load_bucket_keywords_unknown_function_raises():
    with pytest.raises(KeyError):
        load_bucket_keywords(["not_a_real_bucket"])


# --- full filter_posting: supply chain profile shape -------------------------------------------
def criteria(**overrides) -> CriteriaConfig:
    base = {
        "functions": ["planning", "procurement", "logistics"],
        "salary_floor": 120_000,
        "keep_if_salary_unknown": True,
        "exclude": {"contract": 12, "clearance": True, "no_sponsorship": True},
        "location": {"home_base": "Springfield, IL", "metros": ["Springfield"]},
    }
    base.update(overrides)
    return CriteriaConfig.model_validate(base)


def posting(**overrides) -> RawPosting:
    base = dict(
        source="greenhouse",
        external_id="1",
        company="Acme Corp",
        title="Senior Demand Planner",
        location="Austin, TX",
        description="Own the S&OP process for our supply chain team.",
    )
    base.update(overrides)
    return RawPosting.model_validate(base)


def test_filter_posting_passes():
    result = filter_posting(posting(), criteria())
    assert result.status == "filtered"
    assert result.function == "planning"
    assert result.seniority == "senior_ic"


def test_filter_posting_rejects_non_us_location():
    result = filter_posting(posting(location="London, United Kingdom"), criteria())
    assert result.status == "rejected_filter"
    assert result.reason == "location_not_us"


def test_filter_posting_rejects_staffing_agency():
    result = filter_posting(posting(company="Robert Half"), criteria())
    assert result.status == "rejected_filter"
    assert result.reason == "staffing_agency"


def test_filter_posting_rejects_clearance():
    result = filter_posting(posting(description="Must be able to obtain a security clearance."), criteria())
    assert result.status == "rejected_filter"
    assert result.reason == "security_clearance"


def test_filter_posting_rejects_short_contract():
    result = filter_posting(posting(description="This is a 6-month contract role."), criteria())
    assert result.status == "rejected_filter"
    assert result.reason == "contract_6mo"


def test_filter_posting_allows_long_contract():
    result = filter_posting(posting(description="This is a 18-month contract role."), criteria())
    assert result.status == "filtered"


def test_filter_posting_rejects_unmatched_function():
    result = filter_posting(posting(title="Regional Manager", description="Build widgets."), criteria())
    assert result.status == "rejected_filter"
    assert result.reason == "function_not_matched"


def test_filter_posting_rejects_salary_below_min():
    result = filter_posting(
        posting(description="S&OP planner role. Pay: $80,000 - $95,000 annually."), criteria()
    )
    assert result.status == "rejected_filter"
    assert result.reason == "salary_below_min"


def test_filter_posting_flags_unknown_salary_instead_of_excluding():
    result = filter_posting(posting(), criteria())  # no salary anywhere in the text
    assert result.status == "filtered"
    assert result.salary_min is None and result.salary_max is None


def test_filter_posting_excludes_unknown_salary_when_configured():
    result = filter_posting(posting(), criteria(keep_if_salary_unknown=False))
    assert result.status == "rejected_filter"
    assert result.reason == "salary_unknown"


def test_filter_posting_prefers_raw_posting_salary_over_parsed_text():
    p = posting(salary_min=130_000, salary_max=160_000, description="mentions $50,000 elsewhere")
    result = filter_posting(p, criteria())
    assert result.salary_min == 130_000 and result.salary_max == 160_000


def test_filter_posting_rejects_too_old(monkeypatch):
    import jobbot.filter as filter_mod

    class FixedDate(date):
        @classmethod
        def today(cls):
            return date(2026, 9, 14)

    monkeypatch.setattr(filter_mod, "date", FixedDate)
    result = filter_posting(posting(posted_at="2026-01-01"), criteria(max_age_days=60))
    assert result.status == "rejected_filter"
    assert result.reason == "too_old"


def test_filter_posting_allows_unknown_age():
    result = filter_posting(posting(posted_at=None), criteria(max_age_days=60))
    assert result.status == "filtered"


def test_filter_posting_rejects_director_plus_title():
    result = filter_posting(posting(title="Director of Supply Chain"), criteria())
    assert result.status == "rejected_filter"
    assert result.reason == "seniority_too_senior"


def test_filter_posting_rejects_excluded_company():
    result = filter_posting(posting(company="Bad Corp"), criteria(exclude={"companies": ["Bad Corp"]}))
    assert result.status == "rejected_filter"
    assert result.reason == "excluded_company"


def test_filter_posting_rejects_excluded_industry():
    result = filter_posting(
        posting(description="We are a leading defense contractor. S&OP role."),
        criteria(exclude={"industries": ["defense contractor"]}),
    )
    assert result.status == "rejected_filter"
    assert result.reason == "excluded_industry"


def test_filter_posting_near_home_true_for_onsite_home_state():
    result = filter_posting(posting(location="Peoria, IL"), criteria())
    assert result.near_home is True


def test_filter_posting_near_home_false_for_remote():
    result = filter_posting(posting(location="Peoria, IL (Remote)"), criteria())
    assert result.near_home is False


# --- full filter_posting: SWE profile shape --------------------------------------------
def swe_criteria(**overrides) -> CriteriaConfig:
    base = {
        "functions": ["backend", "full_stack", "data_engineering", "cloud_platform"],
        "titles": ["Software Engineer", "Senior Software Engineer", "Python Developer"],
        "salary_floor": 120_000,
        "keep_if_salary_unknown": True,
        "exclude": {"contract": 12, "clearance": True, "no_sponsorship": True},
        "location": {"home_base": "Springfield, IL", "metros": ["Springfield"]},
    }
    base.update(overrides)
    return CriteriaConfig.model_validate(base)


def swe_posting(**overrides) -> RawPosting:
    base = dict(
        source="greenhouse",
        external_id="1",
        company="Acme Software Inc",
        title="Senior Software Engineer",
        location="Peoria, IL",
        description="Build backend services in Python and FastAPI. $130,000 - $160,000.",
    )
    base.update(overrides)
    return RawPosting.model_validate(base)


def test_swe_filter_posting_passes():
    result = filter_posting(swe_posting(), swe_criteria())
    assert result.status == "filtered"
    assert result.function == "backend"
    assert result.salary_min == 130_000 and result.salary_max == 160_000


@pytest.mark.parametrize(
    "title",
    [
        "Backend Engineer",
        "Full Stack Engineer",
        "Data Engineer",
        "Platform Engineer",
        "Software Development Engineer II",
        "Python Developer",
        ".NET Developer",
        "Data Platform Engineer",
    ],
)
def test_swe_filter_posting_passes_for_target_titles(title):
    result = filter_posting(swe_posting(title=title), swe_criteria())
    assert result.status == "filtered"


@pytest.mark.parametrize(
    "title,reason",
    [
        ("Staff Software Engineer", "seniority_too_senior"),
        ("Principal Backend Engineer", "seniority_too_senior"),
        ("Director of Engineering", "seniority_too_senior"),
        ("VP of Engineering", "seniority_too_senior"),
        ("Software Engineer Intern", "seniority_too_junior"),
        ("New Grad Software Engineer", "seniority_too_junior"),
        ("Junior Backend Engineer", "seniority_too_junior"),
        ("Software Engineer I", "seniority_too_junior"),
    ],
)
def test_swe_filter_posting_rejects_seniority_band(title, reason):
    result = filter_posting(swe_posting(title=title), swe_criteria())
    assert result.status == "rejected_filter"
    assert result.reason == reason


def test_swe_filter_posting_rejects_unmatched_function():
    result = filter_posting(
        swe_posting(title="Account Executive", description="Own the sales pipeline."), swe_criteria()
    )
    assert result.status == "rejected_filter"
    assert result.reason == "function_not_matched"


def test_swe_filter_posting_rejects_no_sponsorship():
    result = filter_posting(
        swe_posting(description="Backend role. We are unable to sponsor a visa for this position."),
        swe_criteria(),
    )
    assert result.status == "rejected_filter"
    assert result.reason == "no_sponsorship"


def test_swe_filter_posting_rejects_us_citizens_only():
    result = filter_posting(
        swe_posting(description="Backend role. Must be a US citizen. No exceptions."), swe_criteria()
    )
    assert result.status == "rejected_filter"
    assert result.reason == "no_sponsorship"


def test_swe_filter_posting_no_sponsorship_flag_can_be_disabled():
    result = filter_posting(
        swe_posting(description="Backend role. We are unable to sponsor a visa."),
        swe_criteria(exclude={"no_sponsorship": False}),
    )
    assert result.status == "filtered"


def test_swe_filter_posting_rejects_salary_below_floor():
    result = filter_posting(
        swe_posting(description="Backend role in Python. $90,000 - $100,000."), swe_criteria()
    )
    assert result.status == "rejected_filter"
    assert result.reason == "salary_below_min"


def test_swe_filter_posting_remote_any_allows_remote_and_onsite():
    remote_result = filter_posting(swe_posting(location="Remote"), swe_criteria())
    onsite_result = filter_posting(swe_posting(location="Austin, TX"), swe_criteria())
    assert remote_result.status == "filtered" and onsite_result.status == "filtered"


def test_swe_filter_posting_near_home_flag_set_for_home_metro():
    result = filter_posting(swe_posting(location="Springfield, IL"), swe_criteria())
    assert result.near_home is True


def test_swe_filter_posting_data_engineering_matches_pyspark_in_description():
    # a generic title with no bucket keyword falls through to the description
    result = filter_posting(
        swe_posting(
            title="Engineer II, Platform Data",
            description="Build ETL pipelines with PySpark and Databricks. $140,000-$170,000.",
        ),
        swe_criteria(),
    )
    assert result.status == "filtered"
    assert result.function == "data_engineering"


def test_swe_filter_posting_cloud_platform_matches_platform_engineer():
    result = filter_posting(swe_posting(title="Platform Engineer, AWS"), swe_criteria())
    assert result.status == "filtered"
    assert result.function == "cloud_platform"


def test_classify_function_ignores_boilerplate_and_partial_words():
    swe = {
        "backend": ["software engineer", "sde", "iot", "python developer"],
        "data": ["data platform", "pyspark"],
    }
    blurb = "Samsara builds IoT for physical operations. Read the upsides of joining."
    assert classify_function("Enterprise Account Executive", blurb, swe) is None  # one boilerplate hit
    assert classify_function("Insider Sales Rep", "patriot", swe) is None  # 'sde' / 'iot' inside words
    two = "You will own our data platform, built on PySpark."
    assert classify_function("Senior Engineer", two, swe) == "data"  # two distinct keywords
    assert classify_function("SDE II", "", swe) == "backend"


def test_parse_salary_ignores_company_metrics():
    from jobbot.filter import parse_salary

    assert parse_salary("We automate how over $275B in annualized spend flows") is None
    assert parse_salary("Raised $40M. Pay: $180K - $220K") == (180_000, 220_000, "USD")
    assert parse_salary("We serve $5B in spend. Salary $150,000") == (150_000, 150_000, "USD")
    assert parse_salary("$45/hr") == (45 * 2080, 45 * 2080, "USD")
    assert parse_salary("Fertility HRA (up to $10,000 per year)") is None  # a benefit, not pay
