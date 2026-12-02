"""Pure (no browser) form logic: profile.md / screening_answers.md -> answers, form fields ->
actions, validation of the Tier-1 field mapper's output, captcha/confirmation heuristics.
The driver extracts `Field`s from the live DOM and executes the `Action`s; everything that
decides *what* goes into a form lives here so it is testable from recorded fixtures.

Hard rule 2: every value comes verbatim from the profile or the screening answers. A field
we can't answer that way is skipped if optional and stops the application (needs_human) if
required - never guessed. A consent / certification / agreement question is never answered:
the human accepts legal terms themselves, in the open tab, before Confirm submit."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Literal

from pydantic import BaseModel
from pydantic import Field as PField

from jobbot.apply import Stop

DECLINE = "__decline__"  # EEO answer sentinel: pick whichever option means "decline to answer"
LOW_CONFIDENCE = 0.6
CHOICE_KINDS = {"select", "radio", "checkbox", "combobox", "yesno"}

# Profile "Hard no's" + anything identity/financial: stop, never fill.
HARD_NO = re.compile(
    r"social security|\bssn\b|passport|driver'?s licen[cs]e|government[- ]issued|national id|"
    r"\btax id\b|\bbank\b|routing number|account number|background (check|screen)|assessment",
    re.I,
)
# A consent / certification / agreement question (checkbox, yes/no, select) is the human's to
# answer: it accepts legal terms. Never answered by the bot; left for the human in the open tab.
CONSENT = re.compile(
    r"\b(agree\w*|consent\w*|acknowledg\w*|certify|privacy (policy|notice)|terms|arbitration|"
    r"background (check|screen))\b",
    re.I,
)
DECLINE_OPTION = re.compile(
    r"decline|don.?t wish|do not wish|prefer not|not to (say|answer|disclose)|choose not", re.I
)

# label regex -> answer key, matched against the label minus [bracketed] / (parenthesised)
# asides. `short` rules only fire on short labels (a field *named* Phone, not "Are you
# comfortable with phone screens?"). First match wins: "preferred" comes before any other name.
RULES: list[tuple[re.Pattern, str, bool]] = [
    (re.compile(p, re.I), k, short)
    for p, k, short in [
        (r"\bpreferred\b.*\bname\b", "preferred_name", True),
        (r"\bfirst name\b|given name", "first_name", True),
        (r"\blast name\b|family name|surname", "last_name", True),
        (r"^(full |legal )?name\b", "full_name", True),
        (r"\bcurrent (company|employer)\b|^(company|employer)( name)?$", "current_company", True),
        (r"\bcurrent (job )?title\b|^(job )?title$", "current_title", True),
        (r"e-?mail", "email", True),
        (r"phone|mobile", "phone", True),
        (r"linkedin", "linkedin", True),
        (r"website|portfolio", "website", True),
        (r"^country\b", "country", True),
        (r"\b(city|location)\b", "location", True),
        (r"authori[sz]ed.*sponsor|sponsor.*authori[sz]ed", "work_auth_no_sponsor", False),
        (r"sponsor", "sponsorship", False),
        (r"authori[sz]ed to work|eligible to work|legally (able|permitted) to work", "work_auth", False),
        (r"relocat", "relocation", False),
        (r"salary|compensation expectation|desired (pay|compensation)", "salary", False),
        (r"start date|notice period|when can you start|available to start", "start_date", False),
        (r"pronoun", "eeo_pronouns", False),  # before gender: "Gender / pronouns" is a pronoun question
        (r"gender", "eeo_gender", False),
        (r"hispanic|latino|\brace\b|ethnic", "eeo_ethnicity", False),
        (r"veteran", "eeo_veteran", False),
        (r"disabilit", "eeo_disability", False),
    ]
]
SHORT_LABEL = 40
# answers a code rule derives rather than copies from the profile
DERIVED = {"work_auth_no_sponsor"}


@dataclass
class Field:
    """One question on the form, as the driver's DOM extractor reports it."""

    key: str
    kind: str  # text | textarea | file | select | radio | checkbox | combobox | yesno
    label: str
    required: bool
    sel: str
    id: str = ""
    name: str = ""
    path: str = ""  # Ashby data-field-path
    frame: int = 0  # index into page.frames (forms embedded in an iframe)
    options: list[str] = field(default_factory=list)
    option_sels: list[str] = field(default_factory=list)

    @classmethod
    def from_dom(cls, d: dict) -> Field:
        opts = d.pop("options", []) or []
        return cls(**d, options=[o["label"] for o in opts], option_sels=[o["sel"] for o in opts])


@dataclass
class Action:
    field: Field
    op: Literal["fill", "upload", "choose"]
    value: str  # for choose: the option label (or, for a combobox with no known options, the text to type)
    source: str = ""  # shown on the card: profile | rule | screening answer | model | drafted answer
    fallback: bool = False  # pronoun free text: typed only if no pronoun option got picked


# --- profile / screening answers ----------------------------------------------------------

_LINE = re.compile(r"^[ \t]*-[ \t]*([^:\n]+?)[ \t]*:[ \t]*(.*?)[ \t]*$", re.M)


def _clean(v: str) -> str:
    v = v.strip()
    return "" if re.fullmatch(r"\(.*\)", v) else v  # "(yes/no)" template placeholder = unset


def parse_profile(md: str) -> dict[str, str]:
    """`- Label: value` lines -> {label without (parenthetical), lower-case: value}."""
    out = {}
    for label, value in _LINE.findall(md):
        key = re.sub(r"\s*\(.*?\)", "", label).strip().lower()
        out[key] = _clean(value)
    return out


def _yes_no(v: str) -> str:
    v = v.strip().lower()
    return "Yes" if v.startswith("yes") else ("No" if v.startswith("no") else "")


def profile_answers(profile_md: str, email: str) -> dict[str, str]:
    p = parse_profile(profile_md)
    full = p.get("full name", "")
    # explicit lines win: splitting "Mary Ann Smith" can't know which words are the surname
    first, _, last = full.partition(" ")
    first, last = p.get("first name") or first, p.get("last name") or last
    city_state = ", ".join(s.strip() for s in p.get("city, state, zip", "").split(",")[:2] if s.strip())
    auth, sponsor = (
        _yes_no(p.get("authorized to work in the us", "")),
        _yes_no(p.get("will now or in the future require sponsorship", "")),
    )
    eeo_on = p.get("answer these questions", "").lower().startswith("yes")

    def eeo(v: str) -> str:
        return v if eeo_on and v and not v.lower().startswith("decline") else DECLINE

    ans = {
        "full_name": full,
        "first_name": first,
        "last_name": last.strip(),
        "preferred_name": p.get("preferred name", ""),
        "current_company": p.get("current company", ""),
        "current_title": p.get("current title", ""),
        "email": email,
        "phone": p.get("phone", ""),
        "linkedin": p.get("linkedin url", ""),
        "website": p.get("portfolio / website", ""),
        "location": city_state,
        "country": p.get("country", ""),
        "work_auth": auth,
        "sponsorship": sponsor,
        "work_auth_no_sponsor": ("Yes" if auth == "Yes" and sponsor == "No" else "No")
        if auth and sponsor
        else "",
        "relocation": p.get("open to relocation", ""),
        "salary": p.get("salary expectation to state on forms", ""),
        "start_date": p.get("notice period / earliest start date", ""),
        "eeo_gender": eeo(p.get("gender") or p.get("gender / ethnicity", "")),
        "eeo_ethnicity": eeo(p.get("race / ethnicity") or p.get("gender / ethnicity", "")),
        "eeo_veteran": eeo(p.get("veteran status", "")),
        "eeo_disability": eeo(p.get("disability status", "")),
        "eeo_pronouns": eeo(p.get("pronouns", "")),
    }
    return {k: v for k, v in ans.items() if v}


def parse_screening(md: str, company: str) -> dict[str, str]:
    """`- Question → answer` lines plus `### Question` + paragraph blocks. "see Profile",
    empty and (template placeholder) answers are dropped - those come from the profile."""
    out: dict[str, str] = {}
    for q, a in re.findall(r"^[ \t]*-[ \t]*(.+?)[ \t]*→[ \t]*(.*?)[ \t]*$", md, re.M):
        a = _clean(a.strip().strip('"'))
        if a and not a.lower().startswith("see profile"):
            out[q.replace("{company}", company)] = a.replace("{company}", company)
    for q, body in re.findall(r"^###\s*(.+?)\n(.*?)(?=^#|\Z)", md, re.M | re.S):
        a = _clean(body.strip())
        if a and not a.startswith("-"):
            out[q.replace("{company}", company)] = a.replace("{company}", company)
    return out


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", s.lower()).split("*")[0].strip()


def core_label(label: str) -> str:
    """The question without [Optional] / (explanatory) asides: "[Optional] Preferred Full Name
    (The name that you ...)" -> "Preferred Full Name"."""
    return " ".join(re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", label).split()) or label.strip()


def squash(s: str) -> str:
    return " ".join(s.lower().split())


def screening_lookup(label: str, screening: dict[str, str]) -> str | None:
    target = " ".join(_norm(core_label(label)).split())
    best, score = None, 0.0
    for q, a in screening.items():
        r = SequenceMatcher(None, target, " ".join(_norm(core_label(q)).split())).ratio()
        if r > score:
            best, score = a, r
    return best if score >= 0.8 else None


# --- planning ------------------------------------------------------------------------------


_US_STATES = dict(
    x.split(":")
    for x in (
        "AL:Alabama;AK:Alaska;AZ:Arizona;AR:Arkansas;CA:California;CO:Colorado;CT:Connecticut;"
        "DE:Delaware;DC:District of Columbia;FL:Florida;GA:Georgia;HI:Hawaii;ID:Idaho;IL:Illinois;"
        "IN:Indiana;IA:Iowa;KS:Kansas;KY:Kentucky;LA:Louisiana;ME:Maine;MD:Maryland;"
        "MA:Massachusetts;MI:Michigan;MN:Minnesota;MS:Mississippi;MO:Missouri;MT:Montana;"
        "NE:Nebraska;NV:Nevada;NH:New Hampshire;NJ:New Jersey;NM:New Mexico;NY:New York;"
        "NC:North Carolina;ND:North Dakota;OH:Ohio;OK:Oklahoma;OR:Oregon;PA:Pennsylvania;"
        "RI:Rhode Island;SC:South Carolina;SD:South Dakota;TN:Tennessee;TX:Texas;UT:Utah;"
        "VT:Vermont;VA:Virginia;WA:Washington;WV:West Virginia;WI:Wisconsin;WY:Wyoming"
    ).split(";")
)


def city_query(value: str) -> str:
    """What to type into a city autocomplete: the bare city. Greenhouse's location search
    returns nothing for "Springfield, IL" or "Springfield, IL 62701", only for "Springfield"."""
    return value.split(",")[0].strip()


def pick_city(options: list[str], value: str) -> str | None:
    """The suggestion for "City, ST[ ZIP]": starts with the city AND names the state (abbrev or
    full name). Several US cities share a name (Springfield IL / MO), so no state match -> None
    rather than the top suggestion; no state in the profile -> the first city match."""
    city, _, rest = value.partition(",")
    st = rest.split()[0].upper() if rest.split() else ""
    names = {n.lower() for n in (st, _US_STATES.get(st, "")) if n}
    cands = [o for o in options if o.lower().startswith(city.strip().lower())]
    if not names:
        return cands[0] if cands else None
    return next((o for o in cands if any(re.search(rf"\b{re.escape(n)}\b", o.lower()) for n in names)), None)


def pick_option(options: list[str], wanted: str) -> str | None:
    """The option that *is* the wanted answer - exact (case-insensitive), then one containing
    the other, then a near-identical spelling. Never "closest" beyond that (hard rule 2)."""
    if not options:
        return None
    if wanted == DECLINE:
        return next((o for o in options if DECLINE_OPTION.search(o)), None)
    w = wanted.strip().lower()
    for o in options:
        if o.strip().lower() == w:
            return o
    contains = [o for o in options if w and (w in o.lower() or o.lower().strip() in w)]
    if len(contains) == 1:
        return contains[0]
    # "United States +1" (only a non-word suffix) over "United States Minor Outlying Islands"
    starts = [
        o
        for o in contains
        if o.strip().lower().startswith(w) and not re.search(r"[a-z]", o.lower()[len(w) :])
    ]
    if len(starts) == 1:
        return starts[0]
    best = max(options, key=lambda o: SequenceMatcher(None, o.lower(), w).ratio())
    return best if SequenceMatcher(None, best.lower(), w).ratio() >= 0.9 else None


def pick_pronoun(options: list[str], value: str) -> str | None:
    """Profile "he/him" -> the option that starts with the same pronouns ("He/Him",
    "he/him/his"); DECLINE -> the "prefer not to say" option. Never "other"."""
    if value == DECLINE:
        return pick_option(options, DECLINE)
    want = re.findall(r"[a-z]+", value.lower())
    for o in options:
        got = re.findall(r"[a-z]+", o.lower())
        n = min(len(want), len(got))
        if n and got[:n] == want[:n]:
            return o
    return None


def is_pronoun_choice(f: Field) -> bool:
    return f.kind in CHOICE_KINDS and bool(re.search(r"pronoun", core_label(f.label), re.I))


COVER_LETTER = re.compile(r"cover[\s_-]*letter", re.I)


def is_cover_letter(f: Field) -> bool:
    """Greenhouse's file input is labelled "Attach" (id cover_letter), its "Enter manually"
    textarea cover_letter_text: match the id/name too."""
    return bool(COVER_LETTER.search(f"{f.label} {f.id} {f.name}"))


def answer_key(f: Field, standard: dict[str, str]) -> str | None:
    for spec, key in standard.items():
        kind, _, val = spec.partition(":")
        if (
            (kind == "id" and f.id == val)
            or (kind == "name" and f.name == val)
            or (kind == "path" and f.path == val)
        ):
            return key
    label = core_label(f.label)
    for rx, key, short in RULES:
        if (not short or len(label) <= SHORT_LABEL) and rx.search(label):
            return key
    return None


def _resolve(f: Field, value: str, source: str, key: str | None = None) -> Action | None:
    if f.kind in CHOICE_KINDS:
        if not f.options:  # combobox with options only known at runtime (DECLINE: picked there)
            return Action(f, "choose", value, source) if f.kind == "combobox" else None
        opt = (pick_pronoun if key == "eeo_pronouns" else pick_option)(f.options, value)
        return Action(f, "choose", opt, source) if opt else None
    return Action(f, "fill", value, source) if value != DECLINE else None


def is_consent(f: Field) -> bool:
    """A question whose answer accepts terms: certification, consent, acknowledgement,
    agreement, background check. Only choice fields - a text box is never an agreement."""
    if f.kind not in CHOICE_KINDS:
        return False
    return bool(
        CONSENT.search(f.label or f.name)
        # options too: Ashby's "Yes - I consent to receiving SMS" radios sit under a "Phone" label
        or (f.kind in ("checkbox", "radio") and CONSENT.search(" ".join(f.options)))
    )


def plan(
    fields: list[Field], answers: dict[str, str], screening: dict[str, str], standard: dict[str, str]
) -> tuple[list[Action], list[Field], list[Field]]:
    """(actions decided by code, fields left for the models, required consent fields the human
    must answer). Raises Stop on a hard-no. A required cover letter is left in `unknown` for the
    driver's cover-letter step; an optional one is left empty. Pronouns: the option matching the
    profile's; the "if other, my pronouns are" box only when no option matched."""
    actions: list[Action] = []
    unknown: list[Field] = []
    human: list[Field] = []
    pron_text: list[Field] = []
    pron_matched = False
    for f in fields:
        label = f.label or f.name
        if is_consent(f):  # before HARD_NO: a background-check *consent* is the human's click
            if f.required:
                human.append(f)
            continue
        if HARD_NO.search(label):
            raise Stop(
                "needs_human",
                f"form asks for {label[:80]!r} (profile hard no's)",
                [(f, "profile hard no - your call")],
            )
        if is_cover_letter(f):
            if f.required:
                unknown.append(f)
            continue
        key = answer_key(f, standard)
        if f.kind == "file":
            if key == "resume" or re.search(r"resume|\bcv\b", f"{label} {f.id} {f.name}", re.I):
                actions.append(Action(f, "upload", "resume", "rule"))
            elif f.required:
                raise Stop(
                    "needs_human",
                    f"required upload {label[:60]!r} - attach it in the open tab",
                    [(f, "required upload - attach it yourself")],
                )
            continue
        if key == "eeo_pronouns" and f.kind not in CHOICE_KINDS:
            pron_text.append(f)  # decided after the loop, once the pronoun choice is known
            continue
        value = answers.get(key) if key else None
        source = "rule" if key in DERIVED or value == DECLINE else "profile"
        if value is None and key == "preferred_name" and not f.required:
            continue  # no preferred name in the profile: leave it, never the legal name
        if value is None:
            value, source = screening_lookup(label, screening), "screening answer"
        act = _resolve(f, value, source, key) if value else None
        if act:
            actions.append(act)
            pron_matched |= key == "eeo_pronouns" and bool(f.options) and value != DECLINE
        elif key and key.startswith("eeo_") and not f.required:
            continue  # voluntary self-id with no matching "decline" option: leave blank
        else:
            unknown.append(f)
    pron = answers.get("eeo_pronouns", DECLINE)
    for f in pron_text:
        if pron != DECLINE and not pron_matched:  # the driver skips it if a pronoun option got picked
            actions.append(Action(f, "fill", pron, "profile", fallback=True))
        elif f.required:
            unknown.append(f)
    return actions, unknown, human


# --- Tier-1 field mapper ("Form field mapper" runtime prompt) -------------------------------


MAPPER_BATCH = 8  # fields per mapper call: keeps the reply far inside max_tokens


class FieldAction(BaseModel):
    """Compact on purpose (the v2 reply echoed labels/options and was cut off at max_tokens):
    a field by its 1-based `id` in the batch, an option by its number."""

    id: int
    action: Literal["fill", "select", "skip", "needs_human"]
    value: str | None = None  # fill: text copied verbatim from the profile / answers
    option: int | None = None  # select: the option's number
    confidence: float = PField(ge=0, le=1)


class FieldMapping(BaseModel):
    """One "Form field mapper" reply: an entry per field of one batch (<= MAPPER_BATCH)."""

    fields: list[FieldAction]


def mapper_payload(batch: list[Field], profile_md: str, answers: dict, screening: dict) -> dict:
    fields_json = []
    for n, f in enumerate(batch, 1):
        # a dropdown whose options aren't known up front (Greenhouse embed) is answered like a
        # text box: the model, told "combobox", invents an option number
        d: dict = {"id": n, "label": f.label, "type": f.kind if f.options else "text", "required": f.required}
        if f.options:
            d["options"] = {str(i): o for i, o in enumerate(f.options, 1)}
        fields_json.append(d)
    return {
        "fields_json": json.dumps(fields_json, ensure_ascii=False),
        "profile_md": profile_md,
        "answers_json": json.dumps({**answers, **screening}, ensure_ascii=False),
    }


def accept_mapping(
    batch: list[Field], mapping: FieldMapping | None, source_text: str
) -> tuple[list[Action], list[Field]]:
    """One batch's mapper output -> actions, keeping only one of the field's own options or a
    value verbatim in the profile/answers, at confidence >= 0.6. Returns (actions, left)."""
    by_id = {m.id: m for m in (mapping.fields if mapping else []) if m.confidence >= LOW_CONFIDENCE}
    haystack = squash(source_text)
    actions, left = [], []
    for n, f in enumerate(batch, 1):
        m = by_id.get(n)
        v = (m.value or "").strip() if m else ""
        act = None
        if m and m.action in ("fill", "select"):
            if f.options:
                if m.option is not None and 1 <= m.option <= len(f.options):
                    opt = f.options[m.option - 1]
                else:  # an option spelled out instead of numbered: exact text only
                    opt = next((o for o in f.options if v and squash(o) == squash(v)), None)
                act = Action(f, "choose", opt, "model") if opt else None
            elif v and squash(v) in haystack:
                act = Action(f, "choose" if f.kind == "combobox" else "fill", v, "model")
        (actions.append(act) if act else left.append(f))
    return actions, left


# --- free-text questions ("Screening answers" runtime prompt) -------------------------------


def is_free_text(f: Field) -> bool:
    """A paragraph question ("Why do you want to work here?") rather than a short field.
    Judged on the core label: "[Optional, if "other" is selected above] My pronouns are" is a
    short field, not an essay."""
    return f.kind == "textarea" or (f.kind == "text" and len(core_label(f.label)) > SHORT_LABEL)


COVER_LETTER_WORDS = 200


class CoverLetter(BaseModel):
    """One "Cover letter" reply."""

    text: str | None = None
    needs_human: bool = False


def accept_cover_letter(cl: CoverLetter | None, source_text: str) -> tuple[str | None, str]:
    """(the model's letter, "") or (None, why): flagged needs_human / empty, over 200 words, or
    a number (years, %, $, team size) that isn't in the resume / profile / posting (rule 2)."""
    text = (cl.text or "").strip() if cl and not cl.needs_human else ""
    if not text:
        return None, "no draft"
    if len(text.split()) > COVER_LETTER_WORDS:
        return None, f"draft too long ({len(text.split())} words)"
    have = source_text.replace(",", "")
    extra = [n for n in re.findall(r"\d[\d,.]*\d|\d", text) if n.replace(",", "") not in have]
    if extra:
        return None, f"draft has numbers that aren't in your resume: {', '.join(extra[:5])}"
    return text, ""


class ScreeningAnswer(BaseModel):
    question: str
    answer: str | None = None
    source: Literal["canonical", "generated"] = "generated"
    needs_human: bool = False


class ScreeningAnswers(BaseModel):
    answers: list[ScreeningAnswer]


def accept_drafts(
    free: list[Field], result: ScreeningAnswers | None, source_text: str
) -> tuple[list[Action], list[dict], list[Field]]:
    """(fill actions, generated drafts to record for review, fields left unanswered). An answer
    the model flags needs_human, or leaves empty, is left unanswered - never filled. "canonical"
    only counts if the text really is in the profile / screening answers; a generated answer
    is used only on a required question (an optional one is left empty, not invented)."""
    got = result.answers if result else []
    by_q = {" ".join(_norm(a.question).split()): a for a in got}
    haystack = squash(source_text)
    actions, drafts, left = [], [], []
    for i, f in enumerate(free):
        a = by_q.get(" ".join(_norm(f.label).split())) or (got[i] if len(got) == len(free) else None)
        text = (a.answer or "").strip() if a and not a.needs_human else ""
        generated = not (a and a.source == "canonical" and squash(text) in haystack)
        if not text or (generated and not f.required):
            left.append(f)
            continue
        actions.append(Action(f, "fill", text, "drafted answer" if generated else "screening answer"))
        if generated:
            drafts.append({"key": f.key, "sel": f.sel, "frame": f.frame, "question": f.label, "draft": text,
                           "final": text, "written": text})  # fmt: skip
    return actions, drafts, left


# --- page heuristics (Tier 0) -------------------------------------------------------------

CONFIRMED = re.compile(
    r"thank you for (applying|your application|submitting)|thanks for applying|"
    r"application (has been |was )?(successfully )?(submitted|received)|"
    r"we('ve| have) received your application|successfully submitted",
    re.I,
)
CODE_PROMPT = re.compile(
    r"(security|verification|confirmation) code|enter the code|code (we|that we) (just )?sent", re.I
)
FORM_ERROR = re.compile(
    r"(this field is|is) required|please (fill|complete|enter)|there (was|were) (an )?errors?|fix the errors",
    re.I,
)


def classify_page(text: str) -> Literal["submitted", "code", "error", "unclear"]:
    if CODE_PROMPT.search(text):
        return "code"
    if CONFIRMED.search(text):
        return "submitted"
    if FORM_ERROR.search(text):
        return "error"
    return "unclear"


class ConfirmationResult(BaseModel):
    submitted: bool | Literal["unclear"]
    evidence: str = ""
    next_step: str = "none"


def is_captcha_frame(url: str, visible: bool) -> bool:
    """A captcha the human has to solve: a visible hCaptcha/Turnstile frame, or a reCAPTCHA
    checkbox/challenge. Invisible reCAPTCHA v3 / invisible hCaptcha (Ashby, Lever) don't count."""
    u = url.lower()
    if not visible:
        return False
    if "challenges.cloudflare.com" in u:
        return True
    if "hcaptcha" in u:
        return "frame=checkbox" in u or "frame=challenge" in u
    if "recaptcha" in u:
        return "bframe" in u or ("anchor" in u and "size=invisible" not in u)
    return False


def set_profile_email(profile_path: Path, email: str) -> None:
    """Writes the `- Email:` line of profile.md (the single source of the bot's default
    application email); appends one under ## Identity if the line is missing."""
    text = profile_path.read_text() if profile_path.exists() else "## Identity\n"
    line = f"- Email: {email}"
    if re.search(r"^\s*-\s*Email\s*:.*$", text, re.M):
        text = re.sub(r"^\s*-\s*Email\s*:.*$", line, text, count=1, flags=re.M)
    elif "## Identity" in text:
        text = text.replace("## Identity\n", f"## Identity\n{line}\n", 1)
    else:
        text = text.rstrip() + f"\n{line}\n"
    profile_path.write_text(text)


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
