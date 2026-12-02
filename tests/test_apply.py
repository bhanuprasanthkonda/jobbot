"""P3a apply-with-bot, no browser: migration, the approval/submit gate (hard rule 1), the
worker's confirm flow with a fake page, and field planning against DOM extracts recorded from
real public Greenhouse / Lever / Ashby forms (tests/fixtures/apply/*_fields.json, produced by
driver.EXTRACT_JS - test_apply_browser.py checks they still match)."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from jobbot import apply, db, reviews
from jobbot.apply import Stop, driver, forms, greenhouse
from jobbot.apply import ashby as ashby_h
from jobbot.apply import lever as lever_h
from jobbot.config import Profile, Settings, set_env_keys

FX = Path(__file__).parent / "fixtures" / "apply"

PROFILE_MD = """# Profile
## Identity
- Full name: Ada Lovelace
- Preferred name: Ada
- Email: old@example.com
- Phone: +1 555 0100
- City, State, ZIP: San Francisco, CA, 94105
- Country: United States
- LinkedIn URL: https://www.linkedin.com/in/ada-example
- Portfolio / website (optional):

## Work eligibility
- Authorized to work in the US: yes
- Will now or in the future require sponsorship: no
- Open to relocation: (yes / no / only to: …)

## Voluntary self-identification
- Answer these questions: (yes / "decline to answer" on all)
- Veteran status:
- Gender / ethnicity: decline to answer unless I say otherwise
"""

SCREENING_MD = """# Screening answers
## Yes/no & short fields
- Are you legally authorized to work in the US? → see Profile
- Are you 18 or older? → Yes
- Have you worked for {company} before? → No
- How did you hear about us? → "Company careers page"
- Years of supply chain experience →

### Why do you want to work at {company}?
(Write 3–4 sentences in my voice.)
"""

ALL_STATUSES = ["approved", "filling", "awaiting_final_confirm", "confirmed", "submitting",
                "submitted", "failed", "needs_human", "cancelled"]  # fmt: skip


def _posting(conn: sqlite3.Connection, ats: str = "greenhouse", source: str | None = None) -> int:
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, ats_type)"
        " VALUES (?, '8179763', 'h', 'queued', 'project44', 'Planner', ?)",
        (source or ats, ats),
    )
    conn.execute(
        "INSERT OR REPLACE INTO companies (name, ats_type, ats_slug) VALUES ('project44', ?, 'project44')",
        (ats,),
    )
    return conn.execute("SELECT MAX(id) FROM postings").fetchone()[0]


def _fields(name: str) -> list[forms.Field]:
    return [forms.Field.from_dom(d) for d in json.loads((FX / f"{name}_fields.json").read_text())]


def _answers(company: str = "project44"):
    return forms.profile_answers(PROFILE_MD, "bot@example.com"), forms.parse_screening(SCREENING_MD, company)


def _by_key(actions: list[forms.Action]) -> dict[str, forms.Action]:
    return {a.field.key: a for a in actions}


# --- migration -------------------------------------------------------------------------------


def test_migration_040_keeps_rows_and_widens_statuses(tmp_path: Path, monkeypatch):
    old = tmp_path / "migrations"
    shutil.copytree(db.MIGRATIONS_DIR, old)
    (old / "040_apply.sql").unlink()
    monkeypatch.setattr(db, "MIGRATIONS_DIR", old)
    conn = db.connect(tmp_path / "m.db")
    db.migrate(conn)
    pid = _posting(conn)
    conn.execute(
        "INSERT INTO applications (posting_id, status, error) VALUES (?, 'needs_human', 'x')", (pid,)
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE applications SET status = 'awaiting_final_confirm'")

    monkeypatch.setattr(db, "MIGRATIONS_DIR", Path(apply.__file__).parent.parent / "migrations")
    assert db.migrate(conn) == ["040_apply.sql"]
    row = apply.get(conn, pid)
    assert (row["status"], row["error"], row["email"]) == ("needs_human", "x", None)
    for s in ALL_STATUSES:
        conn.execute("UPDATE applications SET status = ?", (s,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE applications SET status = 'bogus'")


# --- state machine + the submit gate (hard rule 1) --------------------------------------------


def test_approve_claim_confirm_cancel(conn):
    pid = _posting(conn)
    assert apply.approve(conn, pid, "a@example.com")
    assert not apply.approve(conn, pid, "b@example.com"), "already in flight"
    assert apply.claim_next(conn) == pid and apply.get(conn, pid)["status"] == "filling"
    assert apply.claim_next(conn) is None
    assert not apply.confirm(conn, pid), "nothing to confirm while filling"
    apply.transition(conn, pid, ("filling",), "awaiting_final_confirm")
    assert apply.confirm(conn, pid) and apply.get(conn, pid)["status"] == "confirmed"
    apply.transition(conn, pid, ("confirmed",), "needs_human", "captcha")
    assert apply.approve(conn, pid, "c@example.com"), "needs_human can be retried"
    row = apply.get(conn, pid)
    assert (row["status"], row["email"], row["error"]) == ("approved", "c@example.com", None)
    assert apply.cancel(conn, pid) and apply.get(conn, pid)["status"] == "cancelled"
    assert apply.claim_next(conn) is None, "a cancelled posting is never claimed"


@pytest.mark.parametrize("confirm_before_submit", [True, False])
@pytest.mark.parametrize("status", [None, *ALL_STATUSES])
def test_submit_gate_refuses_anything_not_approved(conn, monkeypatch, status, confirm_before_submit):
    # every env/flag-shaped thing someone might reach for: none of them is read
    for k in ("JOBBOT_FORCE_SUBMIT", "JOBBOT_SKIP_APPROVAL", "FORCE", "CONFIRM_BEFORE_SUBMIT", "JOBBOT_TEST"):
        monkeypatch.setenv(k, "1")
    pid = _posting(conn)
    if status:
        conn.execute("INSERT INTO applications (posting_id, status) VALUES (?, ?)", (pid, status))
    allowed = {"confirmed"} | (set() if confirm_before_submit else {"filling"})
    if status in allowed:
        apply.assert_may_submit(conn, pid, confirm_before_submit)
        assert apply.get(conn, pid)["status"] == "submitting"
    else:
        with pytest.raises(apply.NotApproved):
            apply.assert_may_submit(conn, pid, confirm_before_submit)
        assert (apply.get(conn, pid) or {"status": None})["status"] == status, "refusal changes nothing"


def test_gate_takes_no_override_argument():
    import inspect

    assert list(inspect.signature(apply.assert_may_submit).parameters) == [
        "conn", "posting_id", "confirm_before_submit",
    ]  # fmt: skip


class FakePage:
    """Records fills; .locator(sel).first.fill(text) is all write_edits needs."""

    frames: list = []

    def __init__(self):
        self.filled: dict[str, str] = {}

    def is_closed(self):
        return False

    def screenshot(self, **kw):
        Path(kw["path"]).write_bytes(b"png")

    def locator(self, sel):
        page = self

        class L:
            first = None

            def fill(self, text):
                page.filled[sel] = text

        loc = L()
        loc.first = loc
        return loc


@pytest.fixture
def worker_rig(conn, tmp_path, monkeypatch):
    d = tmp_path / "profiles" / "ada"
    d.mkdir(parents=True)
    (d / "profile.md").write_text(PROFILE_MD)
    prof = Profile(name="ada", dir=d)
    pid = _posting(conn)
    apply.approve(conn, pid, "bot@example.com")
    apply.claim_next(conn)
    submits: list[int] = []
    monkeypatch.setattr(driver, "fill_form", lambda page, c, shot="pre_submit.png": None)
    monkeypatch.setattr(driver, "submit_and_confirm", lambda page, c: submits.append(c.posting["id"]))

    def make(confirm_before_submit=True):
        s = Settings(vault_path=tmp_path, confirm_before_submit=confirm_before_submit)
        row = conn.execute("SELECT * FROM postings WHERE id = ?", (pid,)).fetchone()
        return driver.Ctx(prof, s, conn, None, row, "bot@example.com")

    return conn, pid, make, submits, monkeypatch


def test_process_waits_for_confirm_then_submits(worker_rig):
    conn, pid, make, submits, mp = worker_rig

    def human_confirms(conn_, pid_, **kw):
        assert apply.get(conn_, pid_)["status"] == "awaiting_final_confirm" and submits == []
        apply.confirm(conn_, pid_)
        return "confirmed"

    mp.setattr(driver, "wait_for_confirm", human_confirms)
    keep = driver.process(FakePage(), make())
    assert submits == [pid] and keep is False
    assert apply.get(conn, pid)["status"] == "submitted"
    assert reviews.state_for(conn, pid).applied, "moves to the Applied page"


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_process_never_submits_on_cancel_or_closed_tab(worker_rig, outcome):
    conn, pid, make, submits, mp = worker_rig

    def human(conn_, pid_, **kw):
        if outcome == "cancelled":
            apply.cancel(conn_, pid_)
        else:
            apply.transition(conn_, pid_, ("awaiting_final_confirm",), "failed", "tab closed before submit")
        return outcome

    mp.setattr(driver, "wait_for_confirm", human)
    keep = driver.process(FakePage(), make())
    assert submits == []
    assert apply.get(conn, pid)["status"] == outcome
    assert keep is False


def test_process_without_confirm_setting_still_needs_the_approval(worker_rig):
    conn, pid, make, submits, _ = worker_rig
    apply.cancel(conn, pid)  # the approval is withdrawn mid-fill
    driver.process(FakePage(), make(confirm_before_submit=False))
    assert submits == [] and apply.get(conn, pid)["status"] == "cancelled"


def test_confirm_wait_has_no_timeout_while_the_tab_is_open(conn):
    """Past the 30 min the application stays awaiting_final_confirm with a "waiting for you"
    note (the human may be finishing it in the tab); only a closed tab ends the wait."""
    pid = _posting(conn)
    conn.execute(
        "INSERT INTO applications (posting_id, status, error) VALUES (?, 'awaiting_final_confirm', ?)",
        (pid, "Still unanswered: X"),
    )
    polls = int(driver.CONFIRM_TIMEOUT / driver.POLL) + 10
    ticks = iter([None] * polls + ["closed"])
    seen = []

    def tick():
        row = apply.get(conn, pid)
        seen.append((row["status"], row["error"]))
        return next(ticks)

    assert driver.wait_for_confirm(conn, pid, sleep=lambda s: None, on_tick=tick) == "failed"
    assert {st for st, _ in seen} == {"awaiting_final_confirm"}, "never failed while the tab was open"
    assert seen[-1][1] == driver.WAITING_NOTE + " · Still unanswered: X"
    assert apply.get(conn, pid)["error"] == "browser tab closed before submit"


def _row(conn, pid):
    return conn.execute("SELECT * FROM postings WHERE id = ?", (pid,)).fetchone()


def test_target_native_generic_and_never(conn):
    gh = _posting(conn, "greenhouse")
    assert apply.target(conn, _row(conn, gh)) == (
        "https://job-boards.greenhouse.io/project44/jobs/8179763",
        greenhouse,
    )
    assert not apply.experimental(conn, _row(conn, gh))
    other = _posting(conn, "smartrecruiters", source="adzuna")
    for url, expect in [
        ("https://careers.acme.example/jobs/1", "generic"),
        (None, None),
        ("https://www.linkedin.com/jobs/view/1", None),  # hard rule 3
        ("https://uk.indeed.com/viewjob?jk=1", None),
        ("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/1", None),
    ]:
        conn.execute("UPDATE postings SET apply_url = ?, url = ? WHERE id = ?", (url, url, other))
        t = apply.target(conn, _row(conn, other))
        assert (t[1].__name__.rsplit(".", 1)[1] if t else None) == expect, url
    wd = _posting(conn, "workday")
    conn.execute("UPDATE postings SET apply_url = 'https://acme.example/x' WHERE id = ?", (wd,))
    assert apply.target(conn, _row(conn, wd)) is None


def test_gate_always_requires_confirm_on_experimental_sites(conn):
    pid = _posting(conn, "smartrecruiters", source="adzuna")
    conn.execute("UPDATE postings SET apply_url = 'https://careers.acme.example/1' WHERE id = ?", (pid,))
    conn.execute("INSERT INTO applications (posting_id, status) VALUES (?, 'filling')", (pid,))
    with pytest.raises(apply.NotApproved):
        apply.assert_may_submit(conn, pid, confirm_before_submit=False)


def test_preflight_needs_resume_and_profile(worker_rig):
    conn, pid, make, _, _ = worker_rig
    c = make()
    with pytest.raises(Stop, match="resume.pdf"):
        driver.preflight(c)
    c.resume.write_bytes(b"%PDF")
    assert driver.preflight(c).startswith("https://job-boards.greenhouse.io/")
    c.answers = {}
    with pytest.raises(Stop, match="profile.md"):
        driver.preflight(c)


# --- profile -> answers ----------------------------------------------------------------------


def test_profile_answers_from_profile_md():
    a, s = _answers()
    assert a["first_name"] == "Ada" and a["last_name"] == "Lovelace" and a["email"] == "bot@example.com"
    assert a["location"] == "San Francisco, CA" and a["country"] == "United States"
    assert (a["work_auth"], a["sponsorship"], a["work_auth_no_sponsor"]) == ("Yes", "No", "Yes")
    assert "relocation" not in a, "template placeholder is not an answer"
    assert "website" not in a
    assert a["eeo_gender"] == a["eeo_veteran"] == forms.DECLINE
    assert s == {"Are you 18 or older?": "Yes", "Have you worked for project44 before?": "No",
                 "How did you hear about us?": "Company careers page"}  # fmt: skip


def test_plan_greenhouse_fixture():
    a, s = _answers()
    static = greenhouse.options((FX / "greenhouse_project44.html").read_text())
    fields = _fields("greenhouse_project44")
    for f in fields:
        f.options = f.options or static.get(f.key, [])
    actions, unknown, human = forms.plan(fields, a, s, greenhouse.STANDARD)
    got = {k: (v.op, v.value) for k, v in _by_key(actions).items()}
    assert got["first_name"] == ("fill", "Ada") and got["email"] == ("fill", "bot@example.com")
    assert got["country"] == ("choose", "United States") and got["candidate-location"] == (
        "choose",
        "San Francisco, CA",
    )
    assert got["resume"] == ("upload", "resume")
    assert got["question_68993449"] == ("fill", "https://www.linkedin.com/in/ada-example")
    assert got["question_68993451"] == ("choose", "Yes"), "authorized without sponsorship"
    assert got["gender"] == ("choose", "Decline To Self Identify")
    assert got["veteran_status"] == ("choose", "I don't wish to answer")
    assert "cover_letter" not in got
    assert got["hispanic_ethnicity"] == ("choose", forms.DECLINE), "options unknown: picked in the open list"
    assert [f.key for f in unknown] == ["question_68993450"], "only the optional Website is left"
    assert human == []


def test_plan_lever_fixture_leaves_role_specific_required_questions():
    a, s = _answers()
    actions, unknown, _ = forms.plan(_fields("lever_loopreturns"), a, s, lever_h.STANDARD)
    got = {v.field.label[:20]: (v.op, v.value) for v in actions}
    assert got["Full name"] == ("fill", "Ada Lovelace") and got["Resume/CV"] == ("upload", "resume")
    assert got["Current location"] == ("fill", "San Francisco, CA")
    assert got["Are you currently el"] == ("choose", "Yes")
    assert got["Do you now or in the"] == ("choose", "No")
    assert got["Gender"] == ("choose", "Decline to self-identify")
    _, left = forms.accept_mapping(unknown, None, PROFILE_MD)  # mapper unavailable
    required = [f.label[:25] for f in left if f.required]
    assert len(required) == 5, required  # on-site, Laravel, AI use, AI tools, why us -> needs_human


def test_plan_ashby_fixture():
    a, s = _answers()
    actions, unknown, _ = forms.plan(_fields("ashby_notion"), a, s, ashby_h.STANDARD)
    got = {k: (v.op, v.value) for k, v in _by_key(actions).items()}
    assert got["_systemfield_name"] == ("fill", "Ada Lovelace")
    assert got["_systemfield_location"] == ("choose", "San Francisco, CA")
    assert got["_systemfield_resume"] == ("upload", "resume")
    assert got["790b5934-74f5-46f5-897a-675b7f37f2f3"] == ("choose", "No"), "sponsorship yes/no buttons"
    assert got["8039f8aa-c269-467e-bdea-dec068474224"] == ("fill", "+1 555 0100")
    labels = {f.label[:20] for f in unknown}
    assert "We work from our off" in labels, "anchor-days question is not in the profile"


def test_hard_no_stops_but_consent_is_left_for_the_human():
    a, s = _answers()
    ssn = forms.Field(key="ssn", kind="text", label="Social Security Number", required=False, sel="x")
    with pytest.raises(Stop, match="hard no"):
        forms.plan([ssn], a, s, {})
    bg_text = forms.Field(key="b", kind="text", label="Background check reference", required=True, sel="x")
    with pytest.raises(Stop, match="hard no"):
        forms.plan([bg_text], a, s, {})

    def f(key, kind, label, required=True, options=("Yes", "No")):
        return forms.Field(key=key, kind=kind, label=label, required=required, sel=key, options=list(options))

    consent = [
        f("c1", "checkbox", "I agree to the privacy policy", options=["I agree"]),
        f("c2", "checkbox", "", options=["By checking this box, I consent to the processing of my data"]),
        f("c3", "combobox", "By agreeing here: (1) I certify that the information I provided is accurate; "
          "and (2) I agree to be bound by the mutual Applicant Arbitration Agreement", options=[]),
        f("c4", "yesno", "Do you consent to a background check?"),
        f("c5", "select", "I acknowledge the above"),
        f("c6", "radio", "Do you agree to our terms?", required=False),  # optional: just left alone
    ]  # fmt: skip
    actions, unknown, human = forms.plan(consent, a, s, {})
    assert actions == [] and unknown == [], "never answered by the bot, never sent to a model"
    assert [x.key for x in human] == ["c1", "c2", "c3", "c4", "c5"]
    cert = f("c7", "select", "Do you have an AWS certification?")
    assert not forms.is_consent(cert), "a certification you hold is a question, not an agreement"


def test_pick_option_never_guesses():
    assert forms.pick_option(["Yes", "No"], "yes") == "Yes"
    assert forms.pick_option(["Male", "I don't wish to answer"], forms.DECLINE) == "I don't wish to answer"
    assert forms.pick_option(["Male", "Female"], forms.DECLINE) is None
    assert forms.pick_option(["Yes", "No"], "Maybe") is None
    assert forms.pick_option(["United States", "United Kingdom"], "United") is None, "ambiguous"
    us = ["United States Minor Outlying Islands", "United States +1"]
    assert forms.pick_option(us, "United States") == "United States +1"


def test_accept_mapping_only_keeps_verbatim_values():
    f1 = forms.Field(key="q1", kind="text", label="Years of SAP", required=True, sel="a")
    f2 = forms.Field(
        key="q2", kind="radio", label="Onsite ok?", required=True, sel="b", options=["Yes", "No"]
    )
    f3 = forms.Field(key="q3", kind="text", label="Favourite colour", required=False, sel="c")
    FA = forms.FieldAction  # noqa: N806
    mapping = forms.FieldMapping(
        fields=[
            FA(id=1, action="fill", value="San Francisco, CA", confidence=0.9),
            FA(id=2, action="select", option=1, confidence=0.55),  # unsure
            FA(id=3, action="fill", value="blue", confidence=0.95),  # invented
        ],
    )
    acts, left = forms.accept_mapping([f1, f2, f3], mapping, PROFILE_MD)
    assert [(x.field.key, x.value, x.source) for x in acts] == [("q1", "San Francisco, CA", "model")]
    assert [f.key for f in left] == ["q2", "q3"]

    def one(**kw):
        return forms.accept_mapping([f2], forms.FieldMapping(fields=[FA(id=1, confidence=0.8, **kw)]), "")[0]

    assert [x.value for x in one(action="select", option=2)] == ["No"], "options by number"
    assert [x.value for x in one(action="select", value="yes")] == ["Yes"], "or spelled out exactly"
    assert one(action="select", value="Y") == [], "not one of the options"
    assert one(action="select", option=3) == [], "no option 3"
    assert one(action="select", option=0) == []


def test_classify_page_and_captcha():
    assert forms.classify_page("Thank you for applying to Acme!") == "submitted"
    assert forms.classify_page("Enter the 8-character security code we sent to you") == "code"
    assert forms.classify_page("Email is required") == "error"
    assert forms.classify_page("Acme careers") == "unclear"
    inv = "https://www.recaptcha.net/recaptcha/api2/anchor?k=x&size=invisible"
    assert not forms.is_captcha_frame(inv, True)
    assert forms.is_captcha_frame("https://www.google.com/recaptcha/api2/anchor?k=x&size=normal", True)
    assert forms.is_captcha_frame(
        "https://newassets.hcaptcha.com/captcha/v1/x/static/hcaptcha.html#frame=challenge", True
    )
    assert not forms.is_captcha_frame("https://newassets.hcaptcha.com/x#frame=challenge", False)
    assert forms.is_captcha_frame("https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x", True)


def test_set_profile_email_and_env_keys(tmp_path: Path):
    p = tmp_path / "profile.md"
    p.write_text(PROFILE_MD)
    forms.set_profile_email(p, "jobs.bot@example.com")
    assert forms.parse_profile(p.read_text())["email"] == "jobs.bot@example.com"
    assert p.read_text().count("Email:") == 1 and "Full name: Ada Lovelace" in p.read_text()

    env = tmp_path / ".env"
    env.write_text("# keep me\nOMLX_API_KEY=abc   # comment\nIMAP_USER=old@example.com\n")
    set_env_keys(env, {"IMAP_USER": "new@example.com", "IMAP_PASSWORD": "pw"})
    assert (
        env.read_text()
        == "# keep me\nOMLX_API_KEY=abc   # comment\nIMAP_USER=new@example.com\nIMAP_PASSWORD=pw\n"
    )
    assert env.stat().st_mode & 0o077 == 0


# --- drafted free-text answers: always reviewed ------------------------------------------------

DRAFT = {"key": "q9", "sel": "[data-jobbot='9']", "question": "Why us?", "draft": "Because X.",
         "final": "Because X.", "written": "Because X."}  # fmt: skip


def test_accept_drafts():
    why = forms.Field(
        key="q9", kind="textarea", label="Why do you want to work at project44?", required=True, sel="s9"
    )
    hard = forms.Field(
        key="q10", kind="textarea", label="Describe your SAP IBP rollout", required=True, sel="s10"
    )
    canon = forms.Field(
        key="q11",
        kind="text",
        label="How did you hear about us? Please be specific here",
        required=False,
        sel="s11",
    )
    # the first live run: the model called invented text "canonical" on optional short fields
    pron_q = '[Optional, if "other" is selected above] My pronouns are'
    pron = forms.Field(key="q12", kind="text", label=pron_q, required=False, sel="s12")
    gov_q = "If you answered Yes, please list the U.S. government entity you worked for. If not, type N/A."
    gov = forms.Field(key="q13", kind="text", label=gov_q, required=True, sel="s13")
    opt = forms.Field(key="q14", kind="textarea", label="Anything else?", required=False, sel="s14")
    assert forms.is_free_text(why) and forms.is_free_text(canon) and forms.is_free_text(gov)
    assert not forms.is_free_text(pron), "short field behind a long [aside]"
    res = forms.ScreeningAnswers(answers=[
        forms.ScreeningAnswer(question=why.label, answer="Draft text.", source="generated"),
        forms.ScreeningAnswer(question=hard.label, answer=None, needs_human=True),
        forms.ScreeningAnswer(question=canon.label, answer="Company careers page", source="canonical"),
        forms.ScreeningAnswer(question=gov.label, answer="N/A.", source="canonical"),
        forms.ScreeningAnswer(question=opt.label, answer="I love it here.", source="canonical"),
    ])  # fmt: skip
    src = SCREENING_MD.replace("{company}", "project44")
    acts, drafts, left = forms.accept_drafts([why, hard, canon, gov, opt], res, src)
    assert [(a.field.key, a.value, a.source) for a in acts] == [
        ("q9", "Draft text.", "drafted answer"),
        ("q11", "Company careers page", "screening answer"),
        ("q13", "N/A.", "drafted answer"),  # "canonical" but not in the answers: reviewed as a draft
    ]
    assert [d["key"] for d in drafts] == ["q9", "q13"] and drafts[0]["final"] == drafts[0][
        "written"
    ] == "Draft text."
    assert left == [hard, opt], "optional + not really canonical: left empty, never invented"
    assert forms.accept_drafts([why], None, src) == ([], [], [why]), "model unavailable -> unanswered"


def test_gate_requires_confirm_when_answers_were_drafted(conn):
    pid = _posting(conn)
    conn.execute("INSERT INTO applications (posting_id, status) VALUES (?, 'filling')", (pid,))
    apply.save_drafts(conn, pid, [DRAFT])
    with pytest.raises(apply.NotApproved):
        apply.assert_may_submit(conn, pid, confirm_before_submit=False)


def test_drafts_force_review_even_without_confirm_setting(worker_rig):
    conn, pid, make, submits, mp = worker_rig

    def fill_with_draft(page, c, shot="pre_submit.png"):
        c.drafts = [dict(DRAFT)]

    mp.setattr(driver, "fill_form", fill_with_draft)
    seen = []

    def human(conn_, pid_, on_tick=None, **kw):
        seen.append(apply.get(conn_, pid_)["status"])
        assert apply.edit_drafts(conn_, pid_, {0: "Because X, and my own detail."})
        on_tick()  # the worker types the edit into the open form
        apply.confirm(conn_, pid_)
        return "confirmed"

    mp.setattr(driver, "wait_for_confirm", human)
    page = FakePage()
    driver.process(page, make(confirm_before_submit=False))
    assert seen == ["awaiting_final_confirm"] and submits == [pid]
    assert page.filled == {DRAFT["sel"]: "Because X, and my own detail."}
    rec = apply.drafts(apply.get(conn, pid))[0]
    assert rec["draft"] == "Because X." and rec["final"] == rec["written"] == "Because X, and my own detail."


def test_edit_drafts_only_while_awaiting(conn):
    pid = _posting(conn)
    conn.execute("INSERT INTO applications (posting_id, status) VALUES (?, 'submitted')", (pid,))
    apply.save_drafts(conn, pid, [DRAFT])
    assert not apply.edit_drafts(conn, pid, {0: "changed"})
    assert apply.drafts(apply.get(conn, pid))[0]["final"] == "Because X."


# --- 2026-10-06 fixes after the first real run (Asana, Greenhouse embed) -----------------------

ASANA_PROFILE = PROFILE_MD.replace(
    "- Portfolio / website (optional):\n",
    "- Portfolio / website (optional): https://ada.example.com\n"
    "- Current company: Analytical Engines Ltd\n- Current title: Programmer\n",
)
ASANA_SCREENING = SCREENING_MD + "\n".join([
    "- Are you a citizen or legal permanent resident of Cuba, Iran, North Korea, Syria or Ukraine"
    " (Crimea region)? (export control) → No",
    "- Do you currently work for, or have you ever worked for, a U.S. government entity"
    " (contractor or employee)? → No, I have never",
    "- If yes, list the U.S. government entity you worked for → N/A",
    "- Have you been employed or otherwise engaged by {company} (incl. as an independent contractor)? → No",
    "- GitHub → https://github.com/ada-example",
])  # fmt: skip


def _asana():
    a = forms.profile_answers(ASANA_PROFILE, "bot@example.com")
    s = forms.parse_screening(ASANA_SCREENING, "Asana")
    return a, s, forms.plan(_fields("greenhouse_asana"), a, s, greenhouse.STANDARD)


def test_plan_asana_fixture():
    """The recorded Asana form (Greenhouse embed: react-select options unknown up front)."""
    _, s, (actions, unknown, human) = _asana()
    got = {k: (v.op, v.value, v.source) for k, v in _by_key(actions).items()}
    assert got["question_67250959"] == ("fill", "Analytical Engines Ltd", "profile"), "Current Company"
    assert got["question_67250960"] == ("fill", "Programmer", "profile"), "Current Title"
    assert got["question_67250962"] == ("fill", "Ada", "profile"), "Preferred Full Name: preferred, not legal"
    assert got["question_67250958"] == ("choose", "No", "profile"), "sponsorship"
    assert got["question_67250963"] == ("choose", "No", "screening answer"), "{company} answer matched"
    assert got["question_67250966"][1] == "https://ada.example.com"
    assert got["52921"] == ("choose", forms.DECLINE, "rule"), "required EEO: decline, picked in the list"
    assert got["resume"] == ("upload", "resume", "rule")
    assert got["question_67250956"] == ("choose", forms.DECLINE, "rule"), "pronouns: self-id off -> decline"
    assert [f.key for f in human] == ["question_68658958", "gdpr_demographic_data_consent_given"], (
        "the arbitration agreement + data consent: the human's, not the bot's or a model's"
    )
    left = {f.key: forms.is_free_text(f) for f in unknown}
    assert left == {
        "question_67250955": False,  # Github Profile -> mapper
        "question_67250961": False,  # export control (long preamble) -> mapper
        "question_67250965": True,  # "list the entity or type N/A" -> screening answers prompt
    }
    assert "Have you been employed or otherwise engaged by Asana (incl. as an independent contractor)?" in s


def test_dictionary_preferred_and_current_job_labels():
    a = forms.profile_answers(ASANA_PROFILE, "x@example.com")

    def key(label):
        return forms.answer_key(forms.Field(key="k", kind="text", label=label, required=False, sel="s"), {})

    assert key("[Optional] Preferred Full Name (The name that you would like to be referred to as.)") == (
        "preferred_name"
    )
    assert key("Preferred First Name") == "preferred_name"
    assert key("Full Name") == "full_name"
    for label in ("Current Company ", "Current Employer", "Company"):
        assert key(label) == "current_company", label
    for label in ("Current Title", "Job Title", "Current job title"):
        assert key(label) == "current_title", label
    assert (a["current_company"], a["current_title"]) == ("Analytical Engines Ltd", "Programmer")
    no_pref = forms.profile_answers(PROFILE_MD.replace("- Preferred name: Ada\n", ""), "x@example.com")
    pref = forms.Field(key="p", kind="text", label="Preferred Full Name", required=False, sel="s")
    acts, unknown, _ = forms.plan([pref], no_pref, {}, {})
    assert acts == [] and unknown == [], "no preferred name: left empty, never the legal name, no model"


def test_eeo_reads_separate_gender_and_race_lines():
    md = PROFILE_MD.replace(
        "- Gender / ethnicity: decline to answer unless I say otherwise\n",
        "- Race / ethnicity: Asian (Indian)\n- Gender: Male\n",
    ).replace('- Answer these questions: (yes / "decline to answer" on all)', "- Answer these questions: yes")
    a = forms.profile_answers(md, "x@example.com")
    assert (a["eeo_gender"], a["eeo_ethnicity"]) == ("Male", "Asian (Indian)")


def test_mapper_payload_is_compact():
    _, _, (_, unknown, _) = _asana()
    a, s = (
        forms.profile_answers(ASANA_PROFILE, "x@example.com"),
        forms.parse_screening(ASANA_SCREENING, "Asana"),
    )
    yn = forms.Field(key="q", kind="select", label="Onsite?", required=True, sel="s", options=["Yes", "No"])
    payload = forms.mapper_payload([*unknown[:2], yn], ASANA_PROFILE, a, s)
    fields = json.loads(payload["fields_json"])
    assert [f["id"] for f in fields] == [1, 2, 3] and fields[2]["options"] == {"1": "Yes", "2": "No"}
    assert "options" not in fields[0], "no empty option lists"
    assert "Have you been employed or otherwise engaged by Asana" in payload["answers_json"]
    props = forms.FieldMapping.model_json_schema()["$defs"]["FieldAction"]["properties"]
    assert set(props) == {"id", "action", "value", "option", "confidence"}, "no label/reason echo"


MAPPER_PROMPT = """---
version: 3
tier: [local_long]
schema: FieldMapping
---
Map fields. JSON only.

Fields:
{{fields_json}}

Profile:
{{profile_md}}

Prepared answers:
{{answers_json}}
"""


class CutOffProvider:
    """A model that answers every field but pads each entry (like v2's echoed labels and
    reasons), with the reply cut at ~4 chars per max_token - the first real run's failure."""

    def __init__(self):
        self.batches: list[int] = []

    def complete(self, *, user, max_tokens, **kw):
        from jobbot.models.providers import Completion

        fields = json.loads(user.split("\n", 1)[0])  # the user turn starts with {{fields_json}}
        self.batches.append(len(fields))
        entries = [
            {"id": f["id"], "action": "fill", "value": "Ada Lovelace", "confidence": 0.9, "note": "x" * 100}
            for f in fields
        ]
        text = json.dumps({"fields": entries})[: max_tokens * 4]
        return Completion(text=text, tokens_in=1000, tokens_out=len(text) // 4, model="fake")


def _mapper_ctx(tmp_path, conn, max_tokens):
    from types import SimpleNamespace

    from jobbot.config import ModelsConfig
    from jobbot.models.prompts import PromptStore
    from jobbot.models.router import Router

    d = tmp_path / "vault" / "Prompts" / "Runtime"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Form field mapper.md").write_text(MAPPER_PROMPT)
    cfg = ModelsConfig.model_validate({
        "mode": "local_only",
        "providers": {"omlx": {"type": "openai_compat", "base_url": "http://x/v1", "local": True}},
        "models": {"local_long": {"provider": "omlx", "model": "m", "max_tokens": max_tokens}},
        "tasks": {"map_form_field": ["local_long"]},
    })  # fmt: skip
    provider = CutOffProvider()
    router = Router(cfg, PromptStore(tmp_path / "vault"), conn, {"omlx": provider})
    c = SimpleNamespace(router=router, profile_md=PROFILE_MD, answers={}, screening={})
    return c, provider


def test_mapper_batches_and_splits_a_cut_off_reply(tmp_path, conn, capsys):
    fields = [
        forms.Field(key=f"q{i}", kind="text", label=f"Question {i}", required=False, sel=f"s{i}")
        for i in range(20)
    ]
    # ~150 chars per entry, 200 tokens ~ 800 chars: 8 entries are cut off, 4 fit
    c, provider = _mapper_ctx(tmp_path, conn, max_tokens=200)
    actions, left = driver._map_unknown(c, fields)
    assert provider.batches == [8, 8, 4, 4, 8, 8, 4, 4, 4], "8 per call; a cut-off 8 (+repair) -> 4 + 4"
    assert [a.field.key for a in actions] == [f.key for f in fields] and left == []
    assert all(a.value == "Ada Lovelace" and a.source == "model" for a in actions)

    c, provider = _mapper_ctx(tmp_path, conn, max_tokens=60)  # even 4 don't fit
    actions, left = driver._map_unknown(c, fields[:8])
    assert actions == [] and left == fields[:8]
    assert provider.batches == [8, 8, 4, 4, 4, 4], "split once, not recursively"
    out = capsys.readouterr().out
    assert "field mapper failed for [Question 0; Question 1; Question 2; Question 3]" in out
    assert "field mapper failed for [Question 4; Question 5; Question 6; Question 7]" in out


def test_consent_left_for_human_blocks_submit_until_answered(worker_rig):
    conn, pid, make, submits, mp = worker_rig
    label = "By agreeing here: I agree to the Arbitration Agreement"
    agree = forms.Field(key="c", kind="combobox", label=label, required=True, sel="[data-jobbot='9']")

    def fill(page, c, shot="pre_submit.png"):
        c.human = [agree]
        c.fields = [{"label": agree.label, "value": "", "source": "you must answer this yourself",
                     "required": True, "flag": True}]  # fmt: skip

    mp.setattr(driver, "fill_form", fill)
    answered = iter(["", "Yes"])  # the human ticks it only after the first Confirm
    mp.setattr(driver, "field_value", lambda page, f: next(answered))
    seen = []

    def human(conn_, pid_, **kw):
        seen.append((apply.get(conn_, pid_)["status"], apply.get(conn_, pid_)["error"]))
        assert submits == []
        apply.confirm(conn_, pid_)
        return "confirmed"

    mp.setattr(driver, "wait_for_confirm", human)
    driver.process(FakePage(), make(confirm_before_submit=False))  # consent forces the review
    assert seen == [
        ("awaiting_final_confirm", None),
        ("awaiting_final_confirm", "Still unanswered: " + agree.label),
    ]
    assert submits == [pid] and apply.get(conn, pid)["status"] == "submitted"
    rec = apply.answers(apply.get(conn, pid))
    assert rec["human"] == [agree.label] and rec["fields"][0]["source"] == "you must answer this yourself"


def test_gate_requires_confirm_when_a_consent_question_was_left(conn):
    pid = _posting(conn)
    conn.execute("INSERT INTO applications (posting_id, status) VALUES (?, 'filling')", (pid,))
    apply.save_answers(conn, pid, human=["I agree to the terms"])
    with pytest.raises(apply.NotApproved):
        apply.assert_may_submit(conn, pid, confirm_before_submit=False)


def test_needs_human_keeps_the_full_list_and_the_field_report(worker_rig):
    conn, pid, make, submits, mp = worker_rig
    long_q = "Asana is seeking the below information for the exclusive and limited purpose of " * 3

    def fill(page, c, shot="pre_submit.png"):
        c.fields = [{"label": "Current Company", "value": "", "source": "no answer", "required": True,
                     "flag": True}]  # fmt: skip
        raise Stop("needs_human", f"no profile answer for 5 required: A; B; C; D; {long_q}")

    mp.setattr(driver, "fill_form", fill)
    assert driver.process(FakePage(), make()) is True
    row = apply.get(conn, pid)
    assert row["status"] == "needs_human" and row["error"].endswith(long_q), "never cut mid-sentence"
    assert apply.answers(row)["fields"][0]["label"] == "Current Company" and submits == []


def test_answers_column_reads_legacy_drafts_list(conn):
    pid = _posting(conn)
    conn.execute(
        "INSERT INTO applications (posting_id, status, answers) VALUES (?, 'filling', ?)",
        (pid, json.dumps([DRAFT])),
    )
    assert apply.drafts(apply.get(conn, pid)) == [DRAFT]
    apply.save_answers(conn, pid, fields=[{"label": "x"}])
    assert apply.answers(apply.get(conn, pid)) == {"drafts": [DRAFT], "fields": [{"label": "x"}]}


def test_explicit_first_last_name_beat_splitting_full_name():
    md = "- Full name: Mary Ann Smith\n- First name: Mary Ann\n- Last name: Smith\n"
    a = forms.profile_answers(md, "bot@example.com")
    assert (a["first_name"], a["last_name"]) == ("Mary Ann", "Smith")
    # template placeholder "(legal; …)" counts as unset -> falls back to splitting the full name
    md = "- Full name: Ada Lovelace\n- First name: (legal; if blank, Full name is split)\n- Last name:\n"
    a = forms.profile_answers(md, "bot@example.com")
    assert (a["first_name"], a["last_name"]) == ("Ada", "Lovelace")


def test_city_autocomplete_types_bare_city_and_picks_matching_state():
    # recorded from Asana's Greenhouse "Location (City)" search, 2026-10-06: only the bare city
    # gets suggestions, and the same city name exists in several states
    opts = [
        "Springfield, Illinois, United States",
        "Springfield, Missouri, United States",
        "Springfield, Manitoba, Canada",
    ]
    assert forms.city_query("Springfield, IL 62701") == "Springfield"
    assert forms.pick_city(opts, "Springfield, IL 62701") == opts[0]
    assert forms.pick_city(opts[1:], "Springfield, IL 62701") is None  # wrong state only -> ask the human
    assert forms.pick_city(opts, "Springfield") == opts[0]
    assert forms.pick_city(["Portland, Oregon, United States"], "Portland, ME") is None


# --- 2026-10-06 hand-off: pronouns, cover letters, notifications -------------------------------

FULL_PROFILE = PROFILE_MD.replace(
    '- Answer these questions: (yes / "decline to answer" on all)', "- Answer these questions: yes, as below"
).replace(
    "- Gender / ethnicity: decline to answer unless I say otherwise\n", "- Gender: Male\n- Pronouns: he/him\n"
)
PRON_LABEL = '[Optional, if "other" is selected above] My pronouns are'
PRON_TEXT = forms.Field(key="t", kind="text", label=PRON_LABEL, required=False, sel="[data-jobbot='t']")


def _pron_select(options):
    return forms.Field(key="p", kind="select", label="Pronouns - how should we refer to you?", required=False,
                       sel="[data-jobbot='p']", options=options)  # fmt: skip


def test_pronouns_pick_the_matching_option_and_leave_the_other_box_empty():
    a = forms.profile_answers(FULL_PROFILE, "x@example.com")
    assert a["eeo_pronouns"] == "he/him"
    opts = ["she/her/hers", "he/him/his", "they/them/theirs", "other (my preference is not reflected above)"]
    acts, unknown, _ = forms.plan([_pron_select(opts), PRON_TEXT], a, {}, {})
    assert [(x.field.key, x.op, x.value) for x in acts] == [("p", "choose", "he/him/his")], "text box: empty"
    assert unknown == []
    assert forms.pick_pronoun(["He/Him", "She/Her", "They/Them", "Prefer not to say"], "he/him") == "He/Him"
    assert forms.pick_pronoun(["He / him / his"], "he/him") == "He / him / his"
    assert forms.pick_pronoun(["she/her", "other"], "he/him") is None, "never 'other', never a guess"


def test_pronoun_text_only_when_no_option_matched():
    a = forms.profile_answers(FULL_PROFILE, "x@example.com")
    acts, _, _ = forms.plan([_pron_select(["she/her", "they/them", "Other"]), PRON_TEXT], a, {}, {})
    assert [(x.field.key, x.value, x.fallback) for x in acts] == [("t", "he/him", True)]
    # options unknown up front (Greenhouse embed react-select): typed + matched live; the text box
    # is a fallback the driver skips once the pronoun option was picked
    combo = forms.Field(key="p", kind="combobox", label="Pronouns", required=False, sel="s")
    acts, _, _ = forms.plan([combo, PRON_TEXT], a, {}, {})
    assert [(x.field.key, x.value, x.fallback) for x in acts] == [
        ("p", "he/him", False),
        ("t", "he/him", True),
    ]


def test_pronouns_respect_the_self_id_switch():
    off = FULL_PROFILE.replace(
        "- Answer these questions: yes, as below", "- Answer these questions: decline to answer"
    )
    a = forms.profile_answers(off, "x@example.com")
    assert a["eeo_pronouns"] == forms.DECLINE
    acts, unknown, _ = forms.plan([_pron_select(["He/Him", "Prefer not to say"]), PRON_TEXT], a, {}, {})
    assert [(x.field.key, x.value) for x in acts] == [("p", "Prefer not to say")] and unknown == []
    acts, unknown, _ = forms.plan([_pron_select(["He/Him", "She/Her"]), PRON_TEXT], a, {}, {})
    assert acts == [] and unknown == [], "no decline option: left blank, nothing typed, no model"


def _cover(kind="file", required=True, **kw):
    return forms.Field(key="cover_letter", kind=kind, label="Cover Letter", required=required, sel="s",
                       id="cover_letter", **kw)  # fmt: skip


def test_cover_letter_optional_is_left_required_goes_to_the_drafting_step():
    a, s = _answers()
    for kind in ("file", "textarea"):
        acts, unknown, _ = forms.plan([_cover(kind, required=False)], a, s, greenhouse.STANDARD)
        assert acts == [] and unknown == [], f"optional {kind}: empty, no model call"
        acts, unknown, _ = forms.plan([_cover(kind)], a, s, greenhouse.STANDARD)
        assert acts == [] and [f.key for f in unknown] == ["cover_letter"], f"required {kind}"
    # Greenhouse's "Enter manually" box is matched by its id even though its label isn't
    manual = forms.Field(key="cover_letter_text", kind="textarea", label="Enter manually", required=False,
                         sel="s", id="cover_letter_text")  # fmt: skip
    assert forms.is_cover_letter(manual)


def test_accept_cover_letter_checks_length_and_numbers():
    src = "Planner at Acme 2019-2024, cut stockouts 18% across 40 SKUs. Posting: 3 sites."
    ok = forms.CoverLetter(text="Dear Hiring Team,\n\nAt Acme I cut stockouts 18% across 40 SKUs.")
    assert forms.accept_cover_letter(ok, src) == (ok.text, "")
    made_up = forms.CoverLetter(text="I cut stockouts 25% at Acme.")
    assert forms.accept_cover_letter(made_up, src) == (
        None,
        "draft has numbers that aren't in your resume: 25",
    )
    long = forms.CoverLetter(text="word " * 201)
    assert forms.accept_cover_letter(long, src)[0] is None
    assert forms.accept_cover_letter(forms.CoverLetter(text=None, needs_human=True), src) == (
        None,
        "no draft",
    )


def test_handoff_notifies_on_ready_and_needs_human(worker_rig, alerts):
    conn, pid, make, submits, mp = worker_rig
    mp.setattr(
        driver, "wait_for_confirm", lambda conn_, pid_, **kw: apply.cancel(conn_, pid_) and "cancelled"
    )
    driver.process(FakePage(), make())
    assert alerts == [("jobbot", "Ready to submit — project44")]
    assert apply.answers(apply.get(conn, pid))["help"] == []

    apply.approve(conn, pid, "bot@example.com")
    apply.claim_next(conn)
    label = "I agree to the (1) Arbitration Agreement"
    agree = forms.Field(key="c", kind="checkbox", label=label, required=True, sel="[data-jobbot='9']")

    def fill(page, c, shot="pre_submit.png"):
        c.help = [driver.handoff.item(agree, "consent - answer it yourself")]
        raise Stop("needs_human", "no profile answer for 1 required: Years", [(agree, "no profile answer")])

    mp.setattr(driver, "fill_form", fill)
    driver.process(FakePage(), make())
    assert alerts[-1] == ("jobbot", "jobbot needs your help — project44: 2 items")
    assert apply.answers(apply.get(conn, pid))["help"] == [
        {"label": "I agree to the Arbitration Agreement", "why": "no profile answer", "draft": False},
        {
            "label": "I agree to the Arbitration Agreement",
            "why": "consent - answer it yourself",
            "draft": False,
        },
    ]
