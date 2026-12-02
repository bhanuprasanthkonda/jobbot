"""Resume PDF -> profile suggestions. Tier 0 (regex) pulls the contact fields; Tier 1 (router task
`extract_profile`, prompt from the vault) does name / education / certifications / skills /
summary. Everything the model returns is checked against the PDF text (hard rule 2: nothing
that is not on the resume), and the result is only ever *suggestions* for the profile form.

Fields a resume cannot contain (work authorization, sponsorship, relocation, salary, start date,
self-identification) are never proposed: FIELD_MAP does not name them and DENY blocks them even
if a label happens to look similar."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass

from pydantic import BaseModel, Field

from jobbot.models.prompts import MissingPrompt
from jobbot.profile_md import ProfileDoc

MAX_PDF_BYTES = 5 * 1024 * 1024
MAX_TEXT_CHARS = 12000  # what a model gets; a resume is ~4k chars, this is the safety net


class SkillGroup(BaseModel):
    group: str = ""  # the resume's own heading for the group, verbatim when it has one
    items: list[str] = Field(default_factory=list)


class ProfileExtract(BaseModel):
    full_name: str = ""
    education: list[str] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    skills: list[SkillGroup] = Field(default_factory=list)
    background_summary: str = ""
    confidence: float = 1.0


class ResumeMarkdown(BaseModel):
    markdown: str


# --- PDF -> text -----------------------------------------------------------------------------
def pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    pages = (p.extract_text() or "" for p in PdfReader(io.BytesIO(data)).pages)
    text = "\n".join(pages).replace("•", "-").replace(" ", " ")
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", text)).strip()


# --- Tier 0 ----------------------------------------------------------------------------------
STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
    "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split()
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)")
_LINKEDIN = re.compile(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[\w%-]+/?", re.I)
_GITHUB = re.compile(r"(?:https?://)?(?:www\.)?github\.com/[\w-]+/?", re.I)
_URL = re.compile(r"https?://[^\s<>)\]]+", re.I)
_CITY = re.compile(
    r"\b([A-Z][A-Za-z.'-]+(?: [A-Z][A-Za-z.'-]+){0,2}),\s*([A-Z]{2})(?:\s+(\d{5}(?:-\d{4})?))?\b"
)


def _https(u: str) -> str:
    return u if u.lower().startswith("http") else "https://" + u


def tier0(text: str) -> dict[str, str]:
    """email, phone, linkedin, website, location - only keys that were found."""
    out: dict[str, str] = {}
    if m := _EMAIL.search(text):
        out["email"] = m.group(0)
    if m := _PHONE.search(text):
        out["phone"] = m.group(0).strip()
    if m := _LINKEDIN.search(text):
        out["linkedin"] = _https(m.group(0)).rstrip("/")
    site = _GITHUB.search(text)
    if site:
        out["website"] = _https(site.group(0)).rstrip("/")
    else:
        site = next((u for u in _URL.findall(text) if "linkedin.com" not in u.lower()), None)
        if site:
            out["website"] = site.rstrip(".,;")
    for m in _CITY.finditer(text[:800]):  # the header; later "City, ST" hits are employers
        if m.group(2) in STATES:
            out["location"] = f"{m.group(1)}, {m.group(2)}" + (f" {m.group(3)}" if m.group(3) else "")
            break
    return out


# --- grounding: nothing on the profile that is not on the resume -------------------------------
# Tokens keep inner dots and trailing +/# so "Node.js", "C++", "C#", ".NET" survive; "/" and "-"
# split ("CI/CD" -> ci, cd), identically for the resume and for the candidate item.
_TOK = re.compile(r"\.?[a-z0-9][a-z0-9+#]*(?:\.[a-z0-9+#]+)*")
# Category words, not skills: a model sometimes lists the heading it saw ("BI tools") as an item.
_GENERIC = {"tools", "languages", "technologies", "software", "frameworks", "libraries", "platforms"}
_GENERIC |= {"methodologies", "skills", "analytics", "databases", "systems", "technical skills"}


def _tokens(s: str) -> list[str]:
    return _TOK.findall(s.lower())


def _phrase_in(item: str, text_toks: list[str]) -> bool:
    """item appears in the resume as a whole run of tokens (so "Java" is not found in
    "JavaScript", and a stray word inside a heading does not count)."""
    t, n = _tokens(item), len(_tokens(item))
    return n > 0 and any(text_toks[i : i + n] == t for i in range(len(text_toks) - n + 1))


def _generic(item: str) -> bool:
    t = _tokens(item)
    return not t or " ".join(t) in _GENERIC or (len(t) <= 3 and t[-1] in {"tools", "languages"})


def _coverage(item: str, text_set: set[str]) -> float:
    t = _tokens(item)
    return sum(w in text_set for w in t) / len(t) if t else 0.0


def ground(ext: ProfileExtract, text: str) -> ProfileExtract:
    """Drop whatever the resume text does not support: the name, certifications and skills must
    appear as whole phrases (and a skill must not be a category word), an education line needs 80%
    of its tokens, and the summary may not contain a number the resume lacks."""
    tt = _tokens(text)
    groups = []
    for g in ext.skills:
        items = list(dict.fromkeys(i.strip() for i in g.items))
        items = [i for i in items if not _generic(i) and _phrase_in(i, tt)]
        if items and g.group.strip():
            groups.append(SkillGroup(group=g.group.strip(), items=items))
        elif items:  # ungrouped: keep the items under a neutral heading
            groups.append(SkillGroup(group="Other", items=items))
    have = set(tt)
    nums = re.findall(r"\d[\d,.]*\d|\d", ext.background_summary)
    plain = text.replace(",", "")
    return ProfileExtract(
        full_name=ext.full_name if _phrase_in(ext.full_name, tt) else "",
        education=[x for x in ext.education if _coverage(x, have) >= 0.8],
        certifications=[x for x in ext.certifications if _phrase_in(x, tt)],
        skills=groups,
        background_summary=ext.background_summary if all(n.replace(",", "") in plain for n in nums) else "",
        confidence=ext.confidence,
    )


# --- Tier 1 (router) -------------------------------------------------------------------------
def run_extract(router, text: str) -> ProfileExtract | None:
    """None = model unavailable / failed (caller says 'model offline')."""
    try:
        res = router.run("extract_profile", {"resume_text": text[:MAX_TEXT_CHARS]}, ProfileExtract)
    except MissingPrompt:
        raise  # a vault problem, not an offline model: the page says so
    except Exception:  # NeedsHuman, connection problems: all mean "offline"
        return None
    return ground(res.data, text)


def run_markdown(router, text: str) -> tuple[str, list[str]] | None:
    """(markdown, warnings) or None if the model is unavailable. Warnings list numbers in the
    output that the PDF text does not contain (rule 2: restructure only, never add)."""
    try:
        res = router.run("resume_to_markdown", {"resume_text": text[:MAX_TEXT_CHARS]}, ResumeMarkdown)
    except MissingPrompt:
        raise
    except Exception:
        return None
    md = res.data.markdown.strip("\n") + "\n"
    have = text.replace(",", "")
    extra = sorted({n for n in re.findall(r"\d[\d,.]*\d|\d", md) if n.replace(",", "") not in have})
    return md, [f"number {n} is not in the PDF text" for n in extra]


# --- suggestions for the profile form --------------------------------------------------------
# A suggestion only ever ADDS: it is made when the field is empty or when the resume has
# something the field lacks, never to replace a value with a poorer one (see _covered).
# (source key, section-heading regex, label regex). Written against the shape of
# profiles/example/profile.md; a profile whose labels differ simply gets fewer suggestions.
FIELD_MAP: list[tuple[str, str, str]] = [
    ("full_name", r"", r"^full name$"),
    ("email", r"", r"^e-?mail"),
    ("phone", r"", r"phone|mobile"),
    ("location", r"", r"^city|zip"),
    ("linkedin", r"", r"linkedin"),
    ("website", r"", r"portfolio|website|github"),
]
EDUCATION = (r"educat", r"^degree|^educat")  # (section regex, label regex); the label may repeat
SKILLS_SECTION = r"skill|tool"  # lines are matched to resume skill groups by label
DENY = re.compile(
    r"eligib|authori[sz]|sponsor|relocat|salary|compens|start date|notice|self-ident|veteran|disab|"
    r"gender|ethnic|remote|hard no|preferred loc",
    re.I,
)
_STOP = {"and", "the", "of", "skills"}


@dataclass
class Suggestion:
    new: str
    old: str
    label: str = ""  # set = a new `- label: new` line to append to the section, not an edit


def _toks(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", s.lower().replace(".", "")))  # "M.S." == "MS"


def _covered(new: str, old: str, threshold: float = 1.0) -> bool:
    """True if `old` already has (at least `threshold` of) what `new` says."""
    nt = _toks(new)
    return not nt or len(nt & _toks(old)) / len(nt) >= threshold


def _label_words(label: str) -> set[str]:
    return _toks(re.sub(r"\(.*?\)", " ", label).replace("&", " and ")) - _STOP


_SKILL_SUFFIX = {"scripting", "methodologies", "methodology", "pipelines", "development", "programming"}


def _skill_covered(item: str, have: str) -> bool:
    """ "Bash Scripting" is on a line that says "Bash"; "SQL Server" is not covered by "SQL"."""
    return _toks(item) - _SKILL_SUFFIX <= _toks(have)


def _split_items(value: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,;]", value) if x.strip()]


def build_suggestions(
    doc: ProfileDoc, tier0_found: dict[str, str], ext: ProfileExtract | None
) -> dict[str, Suggestion]:
    """Input name -> Suggestion. `f<si>_<fi>` edits an existing line (see profile_md.render),
    `t<si>` a text block, `n<si>_<k>` appends a new line (same label) to a section. Only where the
    resume gives something the profile does not already have."""
    vals: dict[str, str] = dict(tier0_found)
    if ext and ext.full_name:
        vals["full_name"] = ext.full_name
    out: dict[str, Suggestion] = {}
    skills_done = False
    for si, sec in enumerate(doc.sections):
        if DENY.search(sec.heading):
            continue
        n_new = 0

        def add_line(label: str, value: str, si=si) -> None:
            nonlocal n_new
            out[f"n{si}_{n_new}"] = Suggestion(value, "", label)
            n_new += 1

        fields = [(fi, f) for fi, f in enumerate(sec.fields) if not DENY.search(f.label)]
        # scalar fields: contact details, name
        for fi, f in fields:
            for key, head_re, label_re in FIELD_MAP:
                if (
                    key in vals
                    and re.search(head_re, sec.heading, re.I)
                    and re.search(label_re, f.label, re.I)
                ):
                    if not _covered(vals[key], f.value):
                        out[f"f{si}_{fi}"] = Suggestion(vals[key], f.value)
                    break
        if not ext:
            continue
        # education: the label may repeat (one line per degree) - one item per line, in order
        if re.search(EDUCATION[0], sec.heading, re.I):
            lines = [(fi, f) for fi, f in fields if re.search(EDUCATION[1], f.label, re.I)]
            if lines:
                todo = [e for e in ext.education if not any(_covered(e, f.value, 0.7) for _, f in lines)]
                empty = [fi for fi, f in lines if not f.value]
                for fi, item in zip(empty, todo, strict=False):
                    out[f"f{si}_{fi}"] = Suggestion(item, "")
                for item in todo[len(empty) :]:
                    add_line(lines[-1][1].label, item)
        # skills: resume groups -> existing lines by (loose) label, else new lines
        if not skills_done and fields and re.search(SKILLS_SECTION, sec.heading, re.I):
            skills_done = True
            have = " ".join(f.value for _, f in fields)
            for g in ext.skills:
                missing = [i for i in g.items if not _skill_covered(i, have)]
                if not missing:
                    continue
                gw = _label_words(g.group)
                best = max(
                    (
                        (len(gw & _label_words(f.label)) / len(gw | _label_words(f.label)), fi, f)
                        for fi, f in fields
                    ),
                    key=lambda x: x[0],
                    default=(0, 0, None),
                )
                if best[2] is not None and best[0] > 0:
                    _, fi, f = best
                    cur = out.get(f"f{si}_{fi}")
                    base = cur.new if cur else f.value
                    out[f"f{si}_{fi}"] = Suggestion(", ".join([*_split_items(base), *missing]), f.value)
                else:
                    add_line(g.group, ", ".join(missing))
        # text blocks
        if sec.is_text:
            if re.search(r"certif", sec.heading, re.I) and ext.certifications:
                missing = [c for c in ext.certifications if not _covered(c, sec.text, 1.0)]
                if missing:
                    keep = [ln for ln in sec.text.split("\n") if ln.strip("-* ")]
                    out[f"t{si}"] = Suggestion("\n".join([*keep, *(f"- {c}" for c in missing)]), sec.text)
            # "in my words": a summary the user already wrote is never replaced
            elif re.search(r"background|summary|about", sec.heading, re.I) and ext.background_summary:
                if not sec.text.strip("-* \n"):
                    out[f"t{si}"] = Suggestion(ext.background_summary, sec.text)
    return out
