"""Profile tab: profile.md round-trips byte-for-byte, a resume PDF yields Tier-0 contact
suggestions (+ mocked Tier-1 ones), nothing is saved until the user saves, and the raw editors
write verbatim. Recorded fixtures only: the PDF is generated here, the router is a fake."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobbot import profile_md, resume_import
from jobbot.config import Settings
from jobbot.models.router import NeedsHuman
from jobbot.resume_import import ProfileExtract, ResumeMarkdown, SkillGroup
from jobbot.web.app import create_app

EXAMPLE = Path(__file__).parent.parent / "profiles" / "example"

RESUME_LINES = [
    "Jane Q. Doe",
    "Austin, TX 78701 | jane.doe@example.com | (512) 555-0147",
    "linkedin.com/in/janedoe | github.com/janedoe",
    "Senior Demand Planner at Acme Corp, 2019 - 2024. Cut forecast error 18%.",
    "Skills: SAP IBP, Kinaxis, Excel, SQL, Tableau",
    "B.S. Industrial Engineering, Purdue University, 2015",
    "Certified in Planning and Inventory Management (CPIM)",
]


def make_pdf(lines: list[str]) -> bytes:
    """A minimal one-page text PDF (Helvetica, no embedding) that pypdf can read back."""
    esc = lambda s: s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")  # noqa: E731
    body = "BT /F1 11 Tf 14 TL 40 750 Td " + " ".join(f"({esc(x)}) Tj T*" for x in lines) + " ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(body)} >>\nstream\n{body}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offs)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


@dataclass
class FakeResult:
    data: object


class FakeRouter:
    def __init__(self, extract=None, markdown=None):
        self.extract, self.markdown, self.calls = extract, markdown, []

    def run(self, task, payload, schema):
        self.calls.append(task)
        out = self.extract if task == "extract_profile" else self.markdown
        if out is None:
            raise NeedsHuman(task, "model offline")
        return FakeResult(out)


@dataclass
class Rig:
    client: TestClient
    dir: Path
    router: FakeRouter

    def post(self, path, **kw):
        return self.client.post(
            f"/p/alice/profile/{path}", headers={"X-CSRF-Token": self.client.app.state.csrf_token}, **kw
        )


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    d = tmp_path / "profiles" / "alice"
    d.mkdir(parents=True)
    for f in ("profile.md", "screening_answers.md", "base_resume.md"):
        (d / f).write_text((EXAMPLE / f).read_text())
    app = create_app(
        Settings(vault_path=tmp_path / "vault", score_threshold=60, port=8787), tmp_path / "profiles"
    )
    router = FakeRouter()
    app.state.profile_router_factory = lambda prof, conn: router
    return Rig(TestClient(app), d, router)


# --- parser / writer ---------------------------------------------------------------------------
def test_roundtrip_byte_identical_and_single_line_edit():
    text = (EXAMPLE / "profile.md").read_text()
    doc = profile_md.parse(text)
    labels = [f.label for s in doc.sections for f in s.fields]
    assert "Email" in labels and "Veteran status" in labels  # generated from the file, not hardcoded
    assert profile_md.render(doc, {}) == text
    same = {f"f{si}_{fi}": f.value for si, s in enumerate(doc.sections) for fi, f in enumerate(s.fields)}
    assert profile_md.render(doc, same) == text

    out = profile_md.render(doc, {"f0_4": "me@example.com"})
    changed = [(a, b) for a, b in zip(text.split("\n"), out.split("\n"), strict=True) if a != b]
    assert changed == [("- Email:", "- Email: me@example.com")]


def test_hint_survives_clearing_and_text_blocks_edit_in_place():
    text = (EXAMPLE / "profile.md").read_text()
    doc = profile_md.parse(text)
    si = next(i for i, s in enumerate(doc.sections) if s.heading.startswith("Background"))
    ci = next(i for i, s in enumerate(doc.sections) if s.heading.startswith("Certifications"))
    out = profile_md.render(doc, {f"t{si}": "I plan demand.", f"t{ci}": "- CPIM\n- CSCP"})
    redoc = profile_md.parse(out)
    assert redoc.sections[si].text == "I plan demand." and redoc.sections[ci].text == "- CPIM\n- CSCP"
    assert out.startswith("---\nversion: 1\n---\n# Profile\n\n> Fill this in") and "## Education" in out
    # a field with a placeholder hint: the hint is a placeholder, not a value; clearing a value that
    # replaced it leaves the bare label, and clearing an untouched one is a no-op
    set_ = profile_md.render(doc, {"f1_0": "yes"})
    assert "- Authorized to work in the US: yes" in set_
    assert "- Authorized to work in the US:\n" in profile_md.render(profile_md.parse(set_), {"f1_0": ""})
    assert profile_md.render(doc, {"f1_0": ""}) == text


# --- Tier 0 / grounding ------------------------------------------------------------------------
def test_tier0_on_generated_pdf():
    text = resume_import.pdf_text(make_pdf(RESUME_LINES))
    found = resume_import.tier0(text)
    assert found == {
        "email": "jane.doe@example.com",
        "phone": "(512) 555-0147",
        "linkedin": "https://linkedin.com/in/janedoe",
        "website": "https://github.com/janedoe",
        "location": "Austin, TX 78701",
    }


def test_ground_drops_what_the_resume_lacks():
    text = resume_import.pdf_text(make_pdf(RESUME_LINES))
    ext = ProfileExtract(
        full_name="Jane Q. Doe",
        education=["B.S. Industrial Engineering, Purdue University, 2015", "MBA, Harvard, 2020"],
        certifications=["CPIM", "PMP"],
        skills=[
            SkillGroup(group="Planning systems", items=["SAP IBP", "o9"]),
            SkillGroup(group="BI", items=["BI tools", "SQL"]),
        ],
        background_summary="I cut forecast error 18% and 40% of stockouts.",
    )
    g = resume_import.ground(ext, text)
    assert g.full_name == "Jane Q. Doe" and g.education == [ext.education[0]]
    assert g.certifications == ["CPIM"] and [x.items for x in g.skills] == [["SAP IBP"], ["SQL"]]
    assert g.background_summary == ""  # "40" is not on the resume


# --- routes ------------------------------------------------------------------------------------
def snapshot(d: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}


def test_get_renders_generated_form_and_changes_nothing(rig: Rig):
    before = snapshot(rig.dir)
    r = rig.client.get("/p/alice/profile")
    assert r.status_code == 200
    assert 'name="f0_4"' in r.text and "Full name" in r.text and "31 fields empty" in r.text
    assert 'aria-current="page">Profile' in r.text
    assert snapshot(rig.dir) == before


def test_posts_need_csrf(rig: Rig):
    assert rig.client.post("/p/alice/profile/values", data={}).status_code == 403
    assert rig.client.post("/p/alice/profile/file/base_resume", data={"text": "x"}).status_code == 403


def test_save_values_writes_only_changed_lines(rig: Rig):
    path = rig.dir / "profile.md"
    original = path.read_text()
    page = rig.client.get("/p/alice/profile").text
    sig = page.split('name="sig" value="')[1].split('"')[0]
    # unchanged save (browser would send every input, blank ones included) is byte-identical
    doc = profile_md.parse(original)
    data = {f"f{si}_{fi}": f.value for si, s in enumerate(doc.sections) for fi, f in enumerate(s.fields)}
    assert rig.post("values", data={"sig": sig, **data}).status_code == 200
    assert path.read_text() == original
    data["f0_0"] = "Jane Doe"
    r = rig.post("values", data={"sig": sig, **data})
    assert r.status_code == 200 and "Saved" in r.text
    diff = [(a, b) for a, b in zip(original.split("\n"), path.read_text().split("\n"), strict=True) if a != b]
    assert diff == [("- Full name:", "- Full name: Jane Doe")]
    # the page is stale now: a save with the old signature is refused, file untouched
    assert rig.post("values", data={"sig": sig, "f0_0": "X"}).status_code == 422
    assert "- Full name: Jane Doe" in path.read_text()


def test_raw_editors_write_verbatim_and_base_resume_invalidates_summary(rig: Rig):
    cache = rig.dir / "data" / "resume_summary.json"
    cache.parent.mkdir()
    cache.write_text("{}")
    r = rig.post("file/screening_answers", data={"text": "## Q\r\nanswer\r\n"})
    assert r.status_code == 200 and (rig.dir / "screening_answers.md").read_text() == "## Q\nanswer\n"
    assert cache.exists()  # only the base resume invalidates it
    same = (rig.dir / "base_resume.md").read_text()
    rig.post("file/base_resume", data={"text": same})
    assert cache.exists()  # unchanged content: cache stays
    rig.post("file/base_resume", data={"text": "# Base resume\n\n## Summary\nNew.\n"})
    assert (rig.dir / "base_resume.md").read_text() == "# Base resume\n\n## Summary\nNew.\n"
    assert not cache.exists()


def upload(rig: Rig, data: bytes, name="resume.pdf"):
    return rig.post("resume", files={"file": (name, data, "application/pdf")})


def test_upload_rejects_non_pdf_and_oversize(rig: Rig):
    r = upload(rig, b"hello, not a pdf", "resume.pdf")
    assert r.status_code == 422 and "not a PDF" in r.text and not (rig.dir / "resume.pdf").exists()
    r = upload(rig, b"%PDF-" + b"0" * (resume_import.MAX_PDF_BYTES + 1))
    assert r.status_code == 422 and "5 MB" in r.text and not (rig.dir / "resume.pdf").exists()
    r = upload(rig, b"%PDF-1.4 but garbage")
    assert r.status_code == 422 and not (rig.dir / "resume.pdf").exists()


def test_upload_offline_fills_contact_fields_only_and_saves_nothing(rig: Rig):
    before = (rig.dir / "profile.md").read_text()
    r = upload(rig, make_pdf(RESUME_LINES))
    assert r.status_code == 200 and (rig.dir / "resume.pdf").read_bytes().startswith(b"%PDF-")
    assert "model offline — only contact fields were filled" in r.text
    assert 'value="jane.doe@example.com"' in r.text and "from resume" in r.text
    assert 'value="Jane Q. Doe"' not in r.text  # name needs the model
    assert (rig.dir / "profile.md").read_text() == before  # suggestions only
    assert rig.router.calls == ["extract_profile"]


def test_upload_with_model_suggests_old_to_new_and_never_touches_ineligible_fields(rig: Rig):
    rig.router.extract = ProfileExtract(
        full_name="Jane Q. Doe",
        education=["B.S. Industrial Engineering, Purdue University, 2015"],
        certifications=["CPIM"],
        skills=[
            SkillGroup(group="Planning systems", items=["SAP IBP", "Kinaxis"]),
            SkillGroup(group="Analytics", items=["Excel", "SQL", "Tableau"]),
        ],
        background_summary="I plan demand for supply chains.",
    )
    path = rig.dir / "profile.md"
    path.write_text(path.read_text().replace("- Email:\n", "- Email: old@example.com\n"))
    before = path.read_text()
    r = upload(rig, make_pdf(RESUME_LINES))
    assert r.status_code == 200 and "model offline" not in r.text
    assert 'value="Jane Q. Doe"' in r.text and "was: old@example.com" in r.text
    assert 'value="SAP IBP, Kinaxis"' in r.text and "- CPIM" in r.text and "I plan demand" in r.text
    # ineligible fields: no suggestion highlight inside work eligibility / compensation / self-id
    doc = profile_md.parse(before)
    sug = resume_import.build_suggestions(
        doc, resume_import.tier0(resume_import.pdf_text(make_pdf(RESUME_LINES))), rig.router.extract
    )
    touched = {doc.sections[int(k[1:].split("_")[0])].heading for k in sug}
    assert not any(h.startswith(("Work", "Compensation", "Voluntary", "Hard")) for h in touched)
    assert path.read_text() == before
    # accepting = the user saving the pre-filled form: only then does the file change
    page = rig.client.get("/p/alice/profile").text
    assert "from resume" not in page  # a fresh GET shows no suggestions (they are not persisted)


def test_markdown_preview_is_not_saved_and_flags_foreign_numbers(rig: Rig):
    rig.router.markdown = ResumeMarkdown(
        markdown="# Base resume\n\n## Experience\n- Cut forecast error 18% and 99%\n"
    )
    base = (rig.dir / "base_resume.md").read_text()
    assert rig.post("resume/markdown").status_code == 422  # no PDF yet
    upload(rig, make_pdf(RESUME_LINES))
    r = rig.post("resume/markdown")
    assert (
        r.status_code == 200
        and "Preview — not saved" in r.text
        and "Cut forecast error 18% and 99%" in r.text
    )
    assert "number 99 is not in the PDF text" in r.text and "number 18" not in r.text
    assert (rig.dir / "base_resume.md").read_text() == base
    rig.router.markdown = None
    assert "model offline" in rig.post("resume/markdown").text


# --- suggestions never drop information; repeated labels; profile-agnostic skills ----------------
REAL_SHAPE = """# Profile

## Identity
- Full name: Jane Q. Doe
- City, State, ZIP: Springfield, IL 62701

## Education (as on the resume)
- Degree, school, year:
- Degree, school, year:

## Skills / tools I'm comfortable claiming
- Languages & frameworks: Python, Java, FastAPI
- Data: SQL, PostgreSQL
- Cloud & DevOps: AWS, Docker
- Testing: pytest
- Other: Git
"""
DEGREE = "Degree, school, year"


def suggest(profile: str, found: dict | None = None, ext: ProfileExtract | None = None) -> dict:
    return resume_import.build_suggestions(profile_md.parse(profile), found or {}, ext)


def test_suggestion_never_drops_what_the_profile_already_has():
    # the resume has no ZIP: "Springfield, IL" must not replace "Springfield, IL 62701"
    assert suggest(REAL_SHAPE, {"location": "Springfield, IL"}) == {}
    # but a resume that adds the ZIP to a line without one is a suggestion
    bare = REAL_SHAPE.replace("Springfield, IL 62701", "Springfield, IL")
    s = suggest(bare, {"location": "Springfield, IL 62701"})
    assert [(x.new, x.old) for x in s.values()] == [("Springfield, IL 62701", "Springfield, IL")]
    # same value written differently (phone formatting) is not a change
    assert suggest("## Identity\n- Phone: 512-555-0100\n", {"phone": "(512) 555-0100"}) == {}


def test_repeated_label_gets_one_item_per_line_and_extras_append():
    ext = ProfileExtract(education=["M.S. Computer Science, UNCG, 2023", "B.S. Mathematics, NCSU, 2018"])
    s = suggest(REAL_SHAPE, ext=ext)
    assert {k: v.new for k, v in s.items()} == {"f1_0": ext.education[0], "f1_1": ext.education[1]}
    # a line that already holds the first degree gets nothing; the second goes to the empty line
    first = f"- {DEGREE}:\n"
    have = REAL_SHAPE.replace(first, f"- {DEGREE}: MS Computer Science, UNCG, 2023\n", 1)
    assert {k: v.new for k, v in suggest(have, ext=ext).items()} == {"f1_1": ext.education[1]}
    # three degrees, two lines: the third is appended as a new line with the same label
    ext3 = ProfileExtract(education=[*ext.education, "A.A. Business, GTCC, 2016"])
    s = suggest(REAL_SHAPE, ext=ext3)
    assert s["n1_0"].label == DEGREE and s["n1_0"].new == "A.A. Business, GTCC, 2016"
    values = {
        "f1_0": ext3.education[0],
        "f1_1": ext3.education[1],
        "nl1_0": DEGREE,
        "n1_0": ext3.education[2],
    }
    out = profile_md.render(profile_md.parse(REAL_SHAPE), values).split("\n")
    i = out.index(f"- {DEGREE}: " + ext3.education[1])
    assert out[i + 1] == f"- {DEGREE}: A.A. Business, GTCC, 2016" and out[i + 2] == ""
    # an empty new-line input adds nothing
    same = profile_md.render(profile_md.parse(REAL_SHAPE), {"nl1_0": DEGREE, "n1_0": ""})
    assert same == REAL_SHAPE


def test_skill_groups_match_existing_lines_by_label_not_a_fixed_bucket():
    covered = ProfileExtract(
        skills=[
            SkillGroup(group="Languages & Frameworks", items=["Python Development", "FastAPI"]),
            SkillGroup(group="Cloud and DevOps", items=["AWS", "Docker"]),
            SkillGroup(group="Data", items=["SQL"]),
        ]
    )
    assert suggest(REAL_SHAPE, ext=covered) == {}  # everything is already on a line
    more = ProfileExtract(
        skills=[
            SkillGroup(group="Languages", items=["Python", "Go"]),  # loose match: "Languages & frameworks"
            SkillGroup(group="Security", items=["OAuth"]),  # no such line: new line
        ]
    )
    s = suggest(REAL_SHAPE, ext=more)
    assert s["f2_0"].new == "Python, Java, FastAPI, Go" and s["f2_0"].old == "Python, Java, FastAPI"
    assert (s["n2_0"].label, s["n2_0"].new) == ("Security", "OAuth") and len(s) == 2


def test_grounding_needs_whole_phrases_and_rejects_category_words():
    text = "Jane Doe\nSubjects: Data Structures, Programming Languages\n"
    text += "Skills: JavaScript, Node.js/Express, C++, CI/CD"
    items = ["Java", "JavaScript", "Node.js", "C++", "CI/CD", "Programming Languages", "BI tools", "Struct"]
    ext = ProfileExtract(full_name="Jane Doe", skills=[SkillGroup(group="Skills", items=items)])
    g = resume_import.ground(ext, text)
    assert g.skills[0].items == ["JavaScript", "Node.js", "C++", "CI/CD"]
