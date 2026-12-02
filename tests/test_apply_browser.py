"""driver.EXTRACT_JS + execute() in a real headless Chromium on the recorded form HTML (no
network: page.set_content). Skips cleanly when Playwright's browser isn't installed; point
JOBBOT_TEST_CHROMIUM at a Chromium binary to run it against another build."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from jobbot import apply, reviews
from jobbot.apply import HANDLERS, driver, forms, inbox
from tests.test_apply import (  # noqa: F401 - worker_rig: a fixture
    ASANA_PROFILE,
    FULL_PROFILE,
    FX,
    _answers,
    _asana,
    worker_rig,
)


@pytest.fixture(scope="module")
def browser():
    try:
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"playwright unavailable: {e}")
    try:
        b = pw.chromium.launch(headless=True, executable_path=os.environ.get("JOBBOT_TEST_CHROMIUM") or None)
    except Exception as e:  # noqa: BLE001 - browser binary not installed
        pw.stop()
        pytest.skip(
            f"no Chromium for Playwright ({str(e).splitlines()[0][:80]}) - run `playwright install chromium`"
        )
    yield b
    b.close()
    pw.stop()


def _page(browser, name: str):
    page = browser.new_page()
    page.set_content((FX / f"{name}.html").read_text())
    return page


@pytest.mark.parametrize(
    "ats,name",
    [
        ("greenhouse", "greenhouse_project44"),
        ("greenhouse", "greenhouse_asana"),
        ("lever", "lever_loopreturns"),
        ("ashby", "ashby_notion"),
    ],
)
def test_extractor_matches_recorded_fields(browser, ats, name):
    page = _page(browser, name)
    got = page.evaluate(driver.EXTRACT_JS, HANDLERS[ats].SUBMIT)
    assert got == json.loads((FX / f"{name}_fields.json").read_text())
    page.close()


def test_execute_fills_lever_form(browser, tmp_path: Path):
    page = _page(browser, "lever_loopreturns")
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 fake")
    a, s = _answers("Loop Returns")
    fields = driver.extract_fields(page, HANDLERS["lever"].SUBMIT, {})
    actions, _, _ = forms.plan(fields, a, s, HANDLERS["lever"].STANDARD)
    assert all(driver.execute(page, act, resume) for act in actions)
    assert page.input_value("[name=name]") == "Ada Lovelace"
    assert page.input_value("[name=email]") == "bot@example.com"
    assert page.eval_on_selector("[name=resume]", "e => e.files[0].name") == "resume.pdf"
    eligible = next(f for f in fields if f.label.startswith("Are you currently eligible"))
    assert page.is_checked(eligible.option_sels[eligible.options.index("Yes")])
    assert page.input_value("select[name='eeo[gender]']") == "Decline to self-identify"
    assert page.inner_text("body").count("Ada Lovelace") == 0, "values typed into inputs, not the page"
    page.close()


def test_no_visible_captcha_on_fixture(browser):
    page = _page(browser, "ashby_notion")
    assert driver.visible_captcha(page) is None
    page.close()


CODE_FLOW = """<form><input id=first value=Ada>
<button id=submit type=button onclick="step()">Submit application</button></form>
<script>
function step() { document.body.insertAdjacentHTML('beforeend',
  '<p>Enter the 8-character security code we sent to your email</p>' +
  '<input id=security-code><button type=button onclick="verify()">Submit</button>'); }
function verify() { if (document.getElementById('security-code').value === 'Xk9Lm2Qp')
  document.body.innerHTML = '<h1>Thank you for applying!</h1>'; }
</script>"""


def test_submit_enters_emailed_code_then_sees_confirmation(browser, monkeypatch):
    page = browser.new_page()
    page.set_content(CODE_FLOW)
    asked = []
    monkeypatch.setattr(
        inbox, "wait_for", lambda env, since: asked.append(since) or inbox.Found(code="Xk9Lm2Qp")
    )
    c = SimpleNamespace(
        handler=SimpleNamespace(SUBMIT="#submit"),
        email="bot@example.com",
        prof=SimpleNamespace(env=lambda: {"IMAP_USER": "bot@example.com"}),
        router=None,
    )
    driver.submit_and_confirm(page, c)  # returns only when it saw the confirmation
    assert len(asked) == 1 and "Thank you for applying" in page.inner_text("body")
    page.close()


def test_code_for_another_address_is_left_to_the_human(browser):
    page = browser.new_page()
    page.set_content(CODE_FLOW)
    c = SimpleNamespace(
        handler=SimpleNamespace(SUBMIT="#submit"),
        email="me@example.com",
        prof=SimpleNamespace(env=lambda: {"IMAP_USER": "bot@example.com"}),
        router=None,
    )
    with pytest.raises(driver.Stop, match="enter it in the open tab"):
        driver.submit_and_confirm(page, c)
    page.close()


def test_extractor_skips_frames_without_the_ats_submit_button(browser):
    page = browser.new_page()
    page.set_content("<label><input type=checkbox checked> Performance Cookies</label>")  # embedding site
    assert page.evaluate(driver.EXTRACT_JS, HANDLERS["greenhouse"].SUBMIT) == []
    assert len(page.evaluate(driver.EXTRACT_JS, "")) == 1, "generic sites: whole page"
    page.close()


def test_review_fields_lists_everything_and_clears_what_the_bot_didnt_type(browser, tmp_path: Path):
    """The Asana run: 'My pronouns are' held "I use he/him pronouns." and the gov-entity box
    "N/A." with no model answer. Every field is listed with its source; an optional field
    holding a value the bot didn't type (and the profile doesn't have) is cleared, a required
    one only flagged; consent questions are left for the human."""
    page = _page(browser, "greenhouse_asana")
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 fake")
    fields = driver.extract_fields(page, HANDLERS["greenhouse"].SUBMIT, {})
    _, _, (actions, _, human) = _asana()
    typed = {}
    for act in actions:  # the static fixture has no react-select JS: text + upload only
        if act.op != "choose":
            f = next(x for x in fields if x.key == act.field.key)
            act.field = f
            assert driver.execute(page, act, resume)
            typed[f.key] = act
    sel = {f.key: f.sel for f in fields}
    page.fill(sel["question_67250957"], "I use he/him pronouns.")  # optional, not typed by the bot
    page.fill(sel["question_67250965"], "N/A.")  # required, not typed by the bot
    page.eval_on_selector(  # a react-select value nobody chose (optional pronouns select)
        sel["question_67250956"],
        "e => e.closest('[class*=control]').querySelector('[class*=value-container]')"
        ".insertAdjacentHTML('afterbegin', '<div class=\"select__single-value\">he/him/his</div>')",
    )
    human = [next(x for x in fields if x.key == h.key) for h in human]
    rows = driver.review_fields(page, fields, typed, human, [], ASANA_PROFILE)
    assert len(rows) == len(fields)
    by = {f.key: r for f, r in zip(fields, rows, strict=True)}
    assert (by["question_67250959"]["value"], by["question_67250959"]["source"]) == (
        "Analytical Engines Ltd",
        "profile",
    ), "Current Company"
    assert (by["question_67250962"]["value"], by["question_67250962"]["source"]) == ("Ada", "profile")
    assert (by["resume"]["value"], by["resume"]["source"]) == ("resume.pdf", "rule")
    pron = by["question_67250957"]
    assert pron["value"] == "" and pron["flag"] and "cleared" in pron["source"]
    assert "I use he/him pronouns." in pron["source"]
    assert page.input_value(sel["question_67250957"]) == "", "cleared in the form itself"
    gov = by["question_67250965"]
    assert gov["value"] == "N/A." and gov["flag"]
    assert gov["source"] == "already in the field - not typed by the bot", "required: flagged, not cleared"
    assert page.input_value(sel["question_67250965"]) == "N/A."
    assert by["question_67250956"]["value"] == "he/him/his", "react-select value read back"
    assert by["question_67250956"]["source"].startswith("already in the field"), (
        "Backspace can't clear it without react-select's JS: flagged instead"
    )
    agree = by["question_68658958"]
    assert agree["source"] == "you must answer this yourself" and agree["value"] == "" and agree["flag"]
    assert driver.field_value(page, human[1]) == "", "GDPR consent box unticked"
    page.check(human[1].option_sels[0])
    assert driver.field_value(page, human[1]).startswith("By checking this box")
    assert by["question_67250955"] == {"label": "Github Profile", "value": "", "required": False,
                                       "flag": False, "source": "left empty"}  # fmt: skip
    page.close()


# --- 2026-10-06 hand-off: a form filled end to end on a local page, the human submitting ------

FORM = """<form onsubmit="event.preventDefault()">
<div class=field-wrapper><label for=first_name>First Name*</label><input id=first_name required></div>
<div class=field-wrapper><label id=pr-l>Pronouns</label>
  <div class=select__control><input id=pron role=combobox aria-labelledby=pr-l autocomplete=off><div class=opts></div></div></div>
<div class=field-wrapper><label for=pt>[Optional, if "other" is selected above] My pronouns are</label><input id=pt></div>
<div class=field-wrapper><div role=group aria-labelledby=cl-l aria-required=true><div id=cl-l>Cover Letter*</div>
  <label for=cover_letter>Attach</label><input id=cover_letter type=file style="width:1px">
  MANUAL</div></div>
<div class=field-wrapper><input type=checkbox id=agree required><label for=agree>I agree to the Arbitration Agreement</label></div>
<div class=application--submit><button type=submit>Submit application</button></div>
</form>
<script>
const opts = ['she/her/hers', 'he/him/his', 'they/them/theirs', 'other'];
const pron = document.getElementById('pron'), list = pron.nextElementSibling;
pron.addEventListener('input', () => { list.innerHTML = opts.filter(o => o.includes(pron.value))
  .map(o => '<div role=option>' + o + '</div>').join(''); });
list.addEventListener('click', e => { const o = e.target.closest('[role=option]'); if (!o) return;
  pron.value = ''; list.innerHTML = ''; pron.insertAdjacentHTML('beforebegin', '<div class=select__single-value>' + o.textContent + '</div>'); });
function reveal(b) { b.closest('[role=group]').insertAdjacentHTML('beforeend', '<textarea id=cover_letter_text></textarea>'); }
</script>"""
MANUAL = '<button type=button onclick="reveal(this)">Enter manually</button>'
LETTER = "Dear Hiring Team,\n\nAt Analytical Engines Ltd I wrote programs.\n\nSincerely,\nAda Lovelace"


REAL_FILL = driver.fill_form  # worker_rig stubs driver.fill_form out


class FakeRouter:
    def __init__(self):
        self.calls = []

    def run(self, task, payload, schema):
        self.calls.append((task, payload))
        assert task == "cover_letter", task  # nothing else on this form needs a model
        return SimpleNamespace(data=forms.CoverLetter(text=LETTER))


def _fill_local(browser, worker_rig, tmp_path, html):
    conn, pid, make, _, mp = worker_rig
    c = make()
    c.resume.write_bytes(b"%PDF-1.4 fake")
    (c.prof.dir / "base_resume.md").write_text("Programmer, Analytical Engines Ltd, 1843. Wrote programs.")
    c.answers = forms.profile_answers(FULL_PROFILE, "bot@example.com")
    c.router = FakeRouter()
    page_file = tmp_path / "form.html"
    page_file.write_text(html)
    mp.setattr(driver, "preflight", lambda c_: page_file.as_uri())
    page = browser.new_page()
    REAL_FILL(page, c)
    return page, c


def test_fill_picks_pronoun_option_and_types_a_required_cover_letter(browser, worker_rig, tmp_path):
    page, c = _fill_local(browser, worker_rig, tmp_path, FORM.replace("MANUAL", MANUAL))
    assert page.inner_text(".select__single-value") == "he/him/his"
    assert page.input_value("#pt") == "", "an option matched: the 'if other' box stays empty"
    assert page.input_value("#cover_letter_text") == LETTER, "typed into the 'Enter manually' box"
    assert page.eval_on_selector("#cover_letter", "e => e.files.length") == 0
    ((task, payload),) = c.router.calls
    assert payload["base_resume"].startswith("Programmer") and payload["company"] == "project44"
    assert [(d["key"], d["question"], d.get("file")) for d in c.drafts] == [
        ("cover_letter_text", "Cover letter", None)
    ]
    assert not page.is_checked("#agree"), "consent: never the bot's"
    assert [(h.label, h.why, h.draft) for h in c.help] == [
        ("I agree to the Arbitration Agreement", "consent - answer it yourself", False),
        ("Cover letter", "drafted by the bot - check it on the dashboard", True),
    ]
    page.close()


def test_cover_letter_with_only_a_file_input_is_uploaded_as_txt(browser, worker_rig, tmp_path):
    conn, pid, *_ = worker_rig
    page, c = _fill_local(browser, worker_rig, tmp_path, FORM.replace("MANUAL", ""))
    txt = c.receipts / "cover_letter.txt"
    assert txt.read_text() == LETTER + "\n"
    assert page.eval_on_selector("#cover_letter", "e => e.files[0].name") == "cover_letter.txt"
    assert c.drafts[0]["file"] == str(txt)
    # an edit on the Ready card: the worker rewrites the .txt and uploads it again
    apply.save_answers(conn, pid, drafts=c.drafts)
    apply.transition(conn, pid, ("filling",), "awaiting_final_confirm")
    assert apply.edit_drafts(conn, pid, {0: "Dear Hiring Team,\n\nShorter."})
    driver.write_edits(page, c)
    assert txt.read_text() == "Dear Hiring Team,\n\nShorter.\n"
    assert apply.drafts(apply.get(conn, pid))[0]["written"] == "Dear Hiring Team,\n\nShorter."
    page.close()


@pytest.mark.parametrize("already_marked", [False, True])
def test_a_submit_by_the_human_in_the_waiting_tab_is_recorded_once(browser, worker_rig, already_marked):
    """Posting 844: the human answered the consent questions and clicked Submit in the bot's
    window while it waited for Confirm. The page saying "thank you for applying" isn't enough
    while the form is still there; once the form is gone it's recorded: submitted, a note,
    post_submit.png, one applied review - and the bot never clicked Submit."""
    conn, pid, make, submits, _ = worker_rig
    c = make()
    page = browser.new_page()
    page.set_content(
        "<p>Thank you for applying to jobs at project44 - we read every one.</p>"
        "<form><input id=first data-jobbot=1 value=Ada><div class=application--submit>"
        "<button type=submit>Submit</button></div></form>"
    )
    c.form_fields = [
        forms.Field(key="first", kind="text", label="First", required=True, sel='[data-jobbot="1"]')
    ]
    apply.transition(conn, pid, ("filling",), "awaiting_final_confirm")
    if already_marked:  # e.g. 844: marked applied by hand first
        reviews.mark_applied(conn, pid, "ada", "2026-10-06", "by hand")
    assert driver.human_submitted(page, c) is False, "form still there: not submitted"
    human = iter([lambda: None, lambda: page.set_content("<h1>Thank you for applying!</h1>")])
    status = driver.wait_for_confirm(
        conn, pid, sleep=lambda s: next(human)(), on_tick=lambda: driver._tick(page, c, ())
    )
    assert status == "submitted" and submits == []
    row = apply.get(conn, pid)
    assert (row["status"], row["error"]) == ("submitted", driver.HUMAN_SUBMIT)
    assert (c.receipts / "post_submit.png").exists()
    n = conn.execute(
        "SELECT COUNT(*) FROM reviews WHERE posting_id = ? AND action = 'applied'", (pid,)
    ).fetchone()[0]
    assert n == 1
    page.close()


def test_needs_human_tab_is_watched_for_a_human_submit(browser, worker_rig):
    conn, pid, make, *_ = worker_rig
    c = make()
    page = browser.new_page()
    page.set_content("<form><input data-jobbot=1></form>")
    c.form_fields = [forms.Field(key="x", kind="text", label="X", required=True, sel='[data-jobbot="1"]')]
    apply.transition(conn, pid, ("filling",), "needs_human", "no profile answer for 1 required: X")
    driver.watch(page, c)
    assert apply.get(conn, pid)["status"] == "needs_human"
    page.set_content("<h1>Your application has been submitted</h1>")
    driver.watch(page, c)
    assert apply.get(conn, pid)["status"] == "submitted" and reviews.state_for(conn, pid).applied
    page.close()


def test_phone_survives_consent_radios_that_share_its_name(browser, tmp_path: Path):
    """Ashby (Ramp, recorded 2026-12-02): the SMS/WhatsApp consent radios reuse the Phone
    input's name, so both fields got one key and the card read the phone back through the
    radios: "" and flagged as missing."""
    page = _page(browser, "ashby_ramp")
    fields = driver.extract_fields(page, HANDLERS["ashby"].SUBMIT, {})
    assert len({f.key for f in fields}) == len(fields)
    a, s = _answers("Ramp")
    actions, _, _ = forms.plan(fields, a, s, HANDLERS["ashby"].STANDARD)
    for act in actions:
        if act.op != "upload":
            driver.execute(page, act, tmp_path / "r.pdf")
    rows = driver.review_fields(page, fields, {act.field.key: act for act in actions}, [], [], "")
    assert next(r for r in rows if r["label"] == "Phone" and r["source"] == "profile")["value"] == a["phone"]
    sms = next(f for f in fields if f.name == "smsConsent")
    assert forms.is_consent(sms) and not sms.required  # optional consent: left for the human
    page.close()
