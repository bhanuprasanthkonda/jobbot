"""P4 reply tracking: Tier-0 phrase sets on recorded .eml fixtures, matching mail to applied
postings, the sync (read-only IMAP, idempotent, ambiguous -> fake router, unmatched dropped, no
creds -> skip), the dashboard chip + Apply / Ignore endpoints, and the CLI wiring. A fake IMAP
stands in for imaplib and a scripted provider for the model - no network."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobbot import cli, db, replies, reviews
from jobbot.apply import inbox
from jobbot.config import ModelsConfig, Profile, Settings
from jobbot.models.prompts import PromptStore
from jobbot.models.router import NeedsHuman, Router
from jobbot.web.app import create_app
from tests.conftest import FakeProvider
from tests.test_web import _make_profile

EML = Path(__file__).parent / "fixtures" / "replies"
NOW = datetime(2026, 10, 12, 12, 0, 0, tzinfo=UTC)
ENV = {"IMAP_HOST": "imap.example.com", "IMAP_USER": "bot@example.com", "IMAP_PASSWORD": "pw"}

PROMPT = """---
version: 1
tier: [local, haiku]
schema: ReplyClass
---
> note line

You classify one email. JSON only.

Subject: {{subject}}

Email text:
{{reply_text}}
"""

# (file, INTERNALDATE) in the order they sit in the fake inbox
INBOX = [
    ("received_ashby.eml", "05-Oct-2026 12:05:00 +0000"),
    ("code_greenhouse.eml", "05-Oct-2026 12:00:30 +0000"),
    ("rejection_greenhouse.eml", "07-Oct-2026 15:00:00 +0000"),
    ("other_company_rejection.eml", "07-Oct-2026 16:00:00 +0000"),
    ("invite_lever.eml", "08-Oct-2026 09:30:00 +0000"),
    ("rejection_data_engineer.eml", "08-Oct-2026 18:00:00 +0000"),
    ("own_domain_invite.eml", "09-Oct-2026 14:00:00 +0000"),
    ("ambiguous_greenhouse.eml", "09-Oct-2026 10:00:00 +0000"),
]


def raw(name: str) -> bytes:
    return (EML / name).read_bytes()


class FakeIMAP:
    """Just enough of imaplib.IMAP4_SSL, read-only: no store / copy / expunge exist, so any
    attempt to mark mail read raises. Every fetch spec is recorded."""

    def __init__(self, files=INBOX):
        self.messages = [(date, raw(name)) for name, date in files]
        self.specs: list[str] = []
        self.searches: list[tuple] = []
        self.readonly = None
        self.opened = 0

    def __call__(self, host):
        self.opened += 1
        return self

    def login(self, user, pw):
        if pw != "pw":
            raise OSError("[AUTHENTICATIONFAILED] Invalid credentials")

    def select(self, box, readonly=False):
        self.readonly = readonly
        return "OK", [b"8"]

    def search(self, charset, *criteria):
        self.searches.append(criteria)
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.messages)))]

    def fetch(self, mid, spec):
        self.specs.append(spec)
        date_, msg = self.messages[int(mid) - 1]
        return "OK", [(f'{int(mid)} (INTERNALDATE "{date_}" BODY[] {{{len(msg)}}}'.encode(), msg), b")"]

    def logout(self):
        pass


def _posting(conn, ext: str, company: str, title: str) -> int:
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, apply_url)"
        " VALUES ('greenhouse', ?, ?, 'queued', ?, ?, ?)",
        (ext, f"h{ext}", company, title, f"https://boards.greenhouse.io/{company.lower()}/jobs/{ext}"),
    )
    return conn.execute("SELECT id FROM postings WHERE external_id = ?", (ext,)).fetchone()[0]


@pytest.fixture
def applied(conn):
    """Acme x2 applied (1 backend, 2 data), Globex never applied (3)."""
    ids = (
        _posting(conn, "1", "Acme", "Senior Backend Engineer"),
        _posting(conn, "2", "Acme", "Data Engineer"),
        _posting(conn, "3", "Globex", "Platform Engineer"),
    )
    reviews.mark_applied(conn, ids[0], "alice", "2026-10-01")
    reviews.mark_applied(conn, ids[1], "alice", "2026-10-01")
    return ids


def make_router(conn, tmp_path, replies_: list) -> tuple[Router, FakeProvider]:
    d = tmp_path / "vault" / "Prompts" / "Runtime"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Reply classifier.md").write_text(PROMPT)
    cfg = ModelsConfig.model_validate({
        "mode": "local_only",
        "providers": {"omlx": {"type": "openai_compat", "base_url": "http://x/v1", "local": True}},
        "models": {"local": {"provider": "omlx", "model": "qwen", "max_tokens": 100}},
        "tasks": {"classify_reply": ["local"]},
    })  # fmt: skip
    fake = FakeProvider(replies=list(replies_))
    return Router(cfg, PromptStore(tmp_path / "vault"), conn, {"omlx": fake}), fake


def never_router():
    pytest.fail("Tier 0 should have decided: the router was asked")


def rows(conn):
    return conn.execute("SELECT * FROM replies ORDER BY id").fetchall()


# --- Tier 0 ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("rejection_greenhouse.eml", "rejected"),
        ("rejection_data_engineer.eml", "rejected"),
        ("other_company_rejection.eml", "rejected"),
        ("invite_lever.eml", "interview"),
        ("own_domain_invite.eml", "interview"),
        ("received_ashby.eml", "received"),
        ("code_greenhouse.eml", "other"),
        ("ambiguous_greenhouse.eml", None),
    ],
)
def test_tier0_kinds_from_recorded_mail(name, kind):
    mail = inbox.parse(raw(name))
    assert replies.classify_tier0(mail.subject, mail.text) == kind


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("We have decided to move\nforward with other candidates for this role.", "rejected"),  # hard-wrapped
        ("We will not be moving forward to the next stage of the process.", "rejected"),  # not an invite
        ("We'd like to invite you to an interview with our team.", "interview"),
        ("If selected, we would like to schedule a call.", None),  # conditional
        ("Should we decide not to proceed, we will tell you.", None),  # conditional
        ("Unfortunately we can't reply to everyone. Thanks for applying to Acme.", None),  # weak -> model
        ("Unfortunately the interviewer is out sick. We regret to inform you of a delay: "
         "we would like to schedule a call next week.", None),  # rejection AND interview phrase
    ],
)  # fmt: skip
def test_tier0_precision_cases(text, kind):
    assert replies.classify_tier0("Hello", text) == kind


# --- matching ----------------------------------------------------------------------------


def _app(pid, company, title, applied_on, label=""):
    words = company.lower()
    return replies.Applied(
        pid, company, title, words, words.replace(" ", ""), label, title.lower(), applied_on
    )


def test_match_ats_names_company_in_display_name_subject_or_body():
    acme = _app(1, "Acme", "Senior Backend Engineer", date(2026, 10, 1))
    for name in ("rejection_greenhouse.eml", "received_ashby.eml", "invite_lever.eml"):
        assert replies.match(inbox.parse(raw(name)), [acme], date(2026, 10, 9)) is acme
    assert replies.match(inbox.parse(raw("other_company_rejection.eml")), [acme], date(2026, 10, 9)) is None
    body_only = inbox.parse(
        b"From: Greenhouse <no-reply@greenhouse.io>\nSubject: Update\n\nThanks for applying to Acme Robotics!"
    )
    robotics = _app(2, "Acme Robotics Inc.", "SWE", date(2026, 10, 1))
    robotics.words, robotics.compact = "acme robotics", "acmerobotics"
    assert replies.match(body_only, [robotics], date(2026, 10, 9)) is robotics
    short = _app(3, "Box", "SWE", date(2026, 10, 1))
    box_in_body = inbox.parse(b"From: Greenhouse <no-reply@greenhouse.io>\nSubject: Update\n\nCheck the box.")
    assert replies.match(box_in_body, [short], date(2026, 10, 9)) is None, (
        "3-letter names need more than the body"
    )


def test_match_own_domain_by_company_name_or_the_postings_host():
    jane = inbox.parse(raw("own_domain_invite.eml"))
    assert replies.match(
        jane, [_app(1, "Acme", "Senior Backend Engineer", date(2026, 10, 1))], date(2026, 10, 9)
    )
    # company name differs from the domain: the posting's own (non-ATS) host stands in
    maple = _app(2, "Maplebear", "SWE", date(2026, 10, 1), label="acme")
    assert replies.match(jane, [maple], date(2026, 10, 9)) is maple
    assert replies.match(jane, [_app(3, "Globex", "SWE", date(2026, 10, 1))], date(2026, 10, 9)) is None


def test_match_picks_the_posting_by_title_then_latest_and_never_before_applying():
    backend = _app(1, "Acme", "Senior Backend Engineer", date(2026, 10, 1))
    data = _app(2, "Acme", "Data Engineer", date(2026, 10, 3))
    data_mail = inbox.parse(raw("rejection_data_engineer.eml"))
    assert replies.match(data_mail, [backend, data], date(2026, 10, 8)) is data
    backend_mail = inbox.parse(raw("rejection_greenhouse.eml"))
    assert replies.match(backend_mail, [data, backend], date(2026, 10, 8)) is backend
    untitled = inbox.parse(raw("ambiguous_greenhouse.eml"))
    assert replies.match(untitled, [backend, data], date(2026, 10, 9)) is data, "latest applied"
    # applied on the 20th: a mail from the 8th can't be the answer
    late = _app(3, "Acme", "Senior Backend Engineer", date(2026, 10, 20))
    assert replies.match(backend_mail, [late], date(2026, 10, 8)) is None
    assert replies.match(backend_mail, [late, backend], date(2026, 10, 8)) is backend
    # two different companies tie (both named in the display name, same length): no guess
    both = inbox.parse(b"From: Acme Zeta <no-reply@greenhouse.io>\nSubject: Update\n\nHello.")
    zeta = _app(6, "Zeta", "Data Engineer", date(2026, 10, 1))
    assert replies.match(both, [backend, zeta], date(2026, 10, 9)) is None


# --- sync --------------------------------------------------------------------------------


def test_sync_stores_matches_read_only_and_drops_the_rest(conn, applied, tmp_path):
    router, fake = make_router(conn, tmp_path, [json.dumps({"kind": "rejected", "confidence": 0.9})])
    imap = FakeIMAP()
    res = replies.sync(conn, "alice", ENV, lambda: router, imap_factory=imap, now=NOW)

    assert res.skipped == "" and res.scanned == 8 and res.known == 0
    assert res.dropped == 1, "the Globex rejection matches nothing applied"
    assert len(res.matches) == 7 and res.unclassified == 0
    assert dict(res.by_kind) == {"rejected": 3, "interview": 2, "received": 1, "other": 1}
    assert dict(res.by_source) == {"tier0": 6, "model": 1}
    assert imap.readonly is True, "INBOX selected read-only"
    assert imap.specs and all("BODY.PEEK[" in s and "BODY[" not in s for s in imap.specs)
    assert imap.searches == [("SINCE", "01-Oct-2026")], "first sync: since the earliest application"

    by_mid = {r["message_id"]: r for r in rows(conn)}
    assert len(by_mid) == 7 and "<rejection-globex-1@mail.greenhouse.example>" not in by_mid
    rej = by_mid["<rejection-acme-1@mail.greenhouse.example>"]
    assert (rej["posting_id"], rej["kind"], rej["source"], rej["state"]) == (
        applied[0],
        "rejected",
        "tier0",
        "pending",
    )
    assert (
        rej["received_at"] == "2026-10-07 15:00:00"
        and rej["sender"] == "Acme <no-reply@us.greenhouse-mail.io>"
    )
    assert rej["model"] is None and rej["prompt_version"] is None
    assert len(rej["snippet"]) <= 200 and "http" not in rej["snippet"]
    data = by_mid["<rejection-acme-data-1@mail.greenhouse.example>"]
    assert data["posting_id"] == applied[1], "title in the subject picks the Data Engineer posting"
    invite = by_mid["<invite-acme-1@mail.lever.example>"]
    assert invite["kind"] == "interview" and invite["posting_id"] == applied[0]
    own = by_mid["<own-domain-acme-1@mail.acme.example>"]
    assert own["kind"] == "interview" and own["posting_id"] == applied[0], "company's own domain"
    code = by_mid["<code-acme-1@mail.greenhouse.example>"]
    assert (code["kind"], code["state"]) == ("other", "ignored"), "nothing to suggest"
    amb = by_mid["<ambiguous-acme-1@mail.greenhouse.example>"]
    assert (amb["kind"], amb["source"], amb["model"], amb["prompt_version"]) == (
        "rejected",
        "model",
        "qwen",
        1,
    )
    # the model saw the subject and the text, not the sender or company
    sent = fake.calls[0]["user"]
    assert "An update on your Acme application" in sent and "candidate portal" in sent
    assert "no-reply" not in sent and "greenhouse" not in sent.lower().replace("greenhouse.example", "")
    assert conn.execute("SELECT scanned_through FROM reply_sync").fetchone()[0] == "2026-10-12 12:00:00"


def test_resync_is_idempotent_and_does_not_ask_the_model_again(conn, applied, tmp_path):
    router, fake = make_router(conn, tmp_path, [json.dumps({"kind": "other", "confidence": 0.9})])
    imap = FakeIMAP()
    replies.sync(conn, "alice", ENV, lambda: router, imap_factory=imap, now=NOW)
    before = [tuple(r) for r in rows(conn)]
    res = replies.sync(conn, "alice", ENV, lambda: never_router(), imap_factory=imap, now=NOW)
    assert res.known == 7 and res.dropped == 1 and res.matches == []
    assert [tuple(r) for r in rows(conn)] == before and len(fake.calls) == 1
    assert imap.searches[-1] == ("SINCE", "11-Oct-2026"), "later syncs start at the last one (a day of slack)"


def test_low_confidence_model_answer_is_other(conn, applied, tmp_path):
    router, _ = make_router(conn, tmp_path, [json.dumps({"kind": "rejected", "confidence": 0.3})])
    res = replies.sync(conn, "alice", ENV, lambda: router, imap_factory=FakeIMAP(), now=NOW)
    assert res.by_source["model"] == 1
    amb = conn.execute("SELECT kind, state FROM replies WHERE message_id LIKE '<ambiguous%'").fetchone()
    assert tuple(amb) == ("other", "ignored")


def test_dry_run_stores_nothing_and_keeps_the_window(conn, applied, tmp_path):
    router, _ = make_router(conn, tmp_path, [json.dumps({"kind": "rejected", "confidence": 0.9})])
    res = replies.sync(conn, "alice", ENV, lambda: router, dry_run=True, imap_factory=FakeIMAP(), now=NOW)
    assert len(res.matches) == 7
    assert rows(conn) == [] and conn.execute("SELECT COUNT(*) FROM reply_sync").fetchone()[0] == 0


def test_a_message_the_model_cant_classify_is_retried_next_sync(conn, applied, tmp_path):
    down, _ = make_router(conn, tmp_path, [])  # no scripted reply: the provider errors -> NeedsHuman
    res = replies.sync(conn, "alice", ENV, lambda: down, imap_factory=FakeIMAP(), now=NOW)
    assert res.unclassified == 1 and len(rows(conn)) == 6
    assert [(m.kind, m.source) for m in res.matches if m.source == "unclassified"] == [("?", "unclassified")]
    assert conn.execute("SELECT COUNT(*) FROM reply_sync").fetchone()[0] == 0, "window not advanced"
    up, _ = make_router(conn, tmp_path, [json.dumps({"kind": "interview", "confidence": 0.8})])
    res = replies.sync(conn, "alice", ENV, lambda: up, imap_factory=FakeIMAP(), now=NOW)
    assert res.known == 6 and res.unclassified == 0 and len(rows(conn)) == 7
    assert conn.execute("SELECT COUNT(*) FROM reply_sync").fetchone()[0] == 1


def test_no_creds_or_nothing_applied_skips_without_connecting(conn, applied):
    def boom(host):
        raise AssertionError("must not connect")

    res = replies.sync(conn, "alice", {}, never_router, imap_factory=boom, now=NOW)
    assert "no IMAP credentials" in res.skipped and res.scanned == 0
    other = db.connect(Path(conn.execute("PRAGMA database_list").fetchone()[2]).with_name("empty.db"))
    db.migrate(other)
    assert "no applied" in replies.sync(other, "alice", ENV, never_router, imap_factory=boom).skipped


def test_applied_includes_bot_submitted_applications(conn):
    pid = _posting(conn, "9", "Initech", "Backend Engineer")
    conn.execute(
        "INSERT INTO applications (posting_id, status, submitted_at)"
        " VALUES (?, 'submitted', '2026-10-06 10:00:00')",
        (pid,),
    )
    (a,) = replies.applied_postings(conn, "alice")
    assert (a.posting_id, a.applied_on) == (pid, date(2026, 10, 6))


def test_a_bad_message_or_login_error_is_not_a_crash_of_the_scan(conn, applied, tmp_path):
    files = [*INBOX, ("rejection_greenhouse.eml", "07-Oct-2026 15:00:00 +0000")]
    imap = FakeIMAP(files)
    imap.messages.append(("09-Oct-2026 10:00:00 +0000", b"\xff\xfe not an email"))
    router, _ = make_router(conn, tmp_path, [json.dumps({"kind": "other", "confidence": 0.9})])
    res = replies.sync(conn, "alice", ENV, lambda: router, imap_factory=imap, now=NOW)
    assert res.known == 1, "the same Message-ID twice is stored once"
    with pytest.raises(OSError, match="AUTHENTICATIONFAILED"):
        replies.sync(
            conn, "alice", ENV | {"IMAP_PASSWORD": "nope"}, never_router, imap_factory=FakeIMAP(), now=NOW
        )


def test_classify_without_a_ladder_raises_for_the_caller(conn, tmp_path):
    router, _ = make_router(conn, tmp_path, [])
    router.cfg.tasks.pop("classify_reply")
    with pytest.raises(KeyError):
        replies.classify(inbox.parse(raw("ambiguous_greenhouse.eml")), lambda: router)
    router.cfg.tasks["classify_reply"] = []
    with pytest.raises(NeedsHuman):
        replies.classify(inbox.parse(raw("ambiguous_greenhouse.eml")), lambda: router)


def test_a_profile_models_yaml_without_classify_reply_borrows_a_ladder(tmp_path):
    from jobbot.config import load_models_config

    f = tmp_path / "models.yaml"
    f.write_text(
        "providers: {omlx: {type: openai_compat, base_url: 'http://x/v1', local: true}}\n"
        "models: {local: {provider: omlx, model: qwen}}\n"
        "tasks: {is_confirmation_page: [local], screening_answers: [local]}\n"
    )
    cfg = load_models_config(f)
    assert cfg.tasks["classify_reply"] == ["local"] and cfg.tasks["cover_letter"] == ["local"]
    real = load_models_config(Path(__file__).parent.parent / "config" / "models.yaml")
    assert real.tasks["classify_reply"] == ["local", "haiku"]


# --- dashboard ---------------------------------------------------------------------------


@pytest.fixture
def web(tmp_path):
    profiles = tmp_path / "profiles"
    prof = _make_profile(profiles, "alice")
    app = create_app(Settings(vault_path=tmp_path / "vault", port=8787), profiles_dir=profiles)
    client = TestClient(app)
    client.headers["X-CSRF-Token"] = app.state.csrf_token
    conn = db.connect(prof.db_path)
    reviews.mark_applied(conn, 1, "alice", "2026-10-01")
    return client, conn


def _reply(conn, n: int, kind: str, received: str, state="pending", subject="Update on your application"):
    conn.execute(
        "INSERT INTO replies (message_id, posting_id, received_at, sender, subject, snippet, kind, source,"
        " state)"
        " VALUES (?, 1, ?, 'Acme Recruiting <no-reply@x.example>', ?, 'snippet', ?, 'tier0', ?)",
        (f"<m{n}@x>", received, subject, kind, state),
    )
    return conn.execute("SELECT id FROM replies WHERE message_id = ?", (f"<m{n}@x>",)).fetchone()[0]


def _state(conn, rid):
    return conn.execute("SELECT state FROM replies WHERE id = ?", (rid,)).fetchone()[0]


def _review_rows(conn):
    return [tuple(r) for r in conn.execute("SELECT profile, action, value, note FROM reviews ORDER BY id")]


def test_applied_page_shows_a_chip_with_apply_and_ignore(web):
    client, conn = web
    rid = _reply(conn, 1, "rejected", "2026-10-07 15:00:00", subject="Update <b>on</b> Acme")
    html = client.get("/p/alice/applied").text
    assert "Looks like: Rejected — Acme Recruiting, 2026-10-07" in html
    assert (
        f'hx-post="/p/alice/replies/{rid}/accept"' in html
        and f'hx-post="/p/alice/replies/{rid}/ignore"' in html
    )
    assert ">Apply</button>" in html and ">Ignore</button>" in html
    assert "<b>on</b>" not in html and "&lt;b&gt;on&lt;/b&gt;" in html, "subject is escaped"
    assert "Looks like" not in client.get("/p/alice/queue").text, "queue only lists postings not yet applied"


def test_apply_writes_exactly_the_status_row_the_dropdown_writes(web):
    client, conn = web
    rid = _reply(conn, 1, "rejected", "2026-10-07 15:00:00")
    resp = client.post(f"/p/alice/replies/{rid}/accept")
    assert resp.status_code == 200
    assert _review_rows(conn)[-1] == ("alice", "status", "rejected", None)
    assert reviews.state_for(conn, 1).status == "rejected" and _state(conn, rid) == "accepted"
    assert "Looks like" not in resp.text and "rejected" in resp.text
    dropdown = client.post("/p/alice/postings/1/status", data={"status": "rejected"})
    assert dropdown.status_code == 200
    assert _review_rows(conn)[-1] == _review_rows(conn)[-2], "same row either way"
    assert client.post(f"/p/alice/replies/{rid}/accept").status_code == 200
    assert len(_review_rows(conn)) == 3, "a second click on a decided suggestion writes nothing"


def test_ignore_marks_it_ignored_and_changes_nothing_else(web):
    client, conn = web
    rid = _reply(conn, 1, "interview", "2026-10-08 09:00:00")
    before = _review_rows(conn)
    resp = client.post(f"/p/alice/replies/{rid}/ignore")
    assert resp.status_code == 200 and "Looks like" not in resp.text
    assert _state(conn, rid) == "ignored" and _review_rows(conn) == before
    assert "Looks like" not in client.get("/p/alice/applied").text


def test_nothing_changes_without_a_click(web):
    client, conn = web
    _reply(conn, 1, "rejected", "2026-10-07 15:00:00")
    before = _review_rows(conn)
    client.get("/p/alice/applied")
    client.get("/p/alice/job/1")
    assert _review_rows(conn) == before and reviews.state_for(conn, 1).status == "applied"


def test_reply_posts_need_csrf_and_a_known_reply(web):
    client, conn = web
    rid = _reply(conn, 1, "rejected", "2026-10-07 15:00:00")
    assert client.post(f"/p/alice/replies/{rid}/accept", headers={"X-CSRF-Token": ""}).status_code == 403
    assert _state(conn, rid) == "pending"
    assert client.post("/p/alice/replies/999/accept").status_code == 404
    assert client.post(f"/p/alice/replies/{rid}/delete").status_code == 422


def test_accepting_supersedes_older_suggestions_but_ignoring_does_not(web):
    client, conn = web
    old = _reply(conn, 1, "interview", "2026-10-02 09:00:00")
    new = _reply(conn, 2, "rejected", "2026-10-08 09:00:00")
    html = client.get("/p/alice/applied").text
    assert html.index("Rejected") < html.index("Interview"), "newest first"
    client.post(f"/p/alice/replies/{new}/ignore")
    assert _state(conn, old) == "pending" and "Looks like: Interview" in client.get("/p/alice/applied").text
    again = _reply(conn, 3, "rejected", "2026-10-09 09:00:00")
    client.post(f"/p/alice/replies/{again}/accept")
    assert _state(conn, old) == "ignored", "the rejection supersedes the older invite"


def test_a_suggestion_for_the_status_it_already_has_is_hidden(web):
    client, conn = web
    _reply(conn, 1, "rejected", "2026-10-07 15:00:00")
    client.post("/p/alice/postings/1/status", data={"status": "rejected"})
    assert "Looks like" not in client.get("/p/alice/applied").text


def test_an_acknowledgement_is_a_got_it_that_writes_no_status(web):
    client, conn = web
    ack = _reply(conn, 1, "received", "2026-10-05 12:00:00")
    html = client.get("/p/alice/applied").text
    assert "Looks like: Application received — Acme Recruiting, 2026-10-05" in html
    assert ">Got it</button>" in html and ">Apply</button>" not in html
    before = _review_rows(conn)
    client.post(f"/p/alice/replies/{ack}/accept")
    assert _state(conn, ack) == "accepted" and _review_rows(conn) == before
    ack2 = _reply(conn, 2, "received", "2026-10-06 12:00:00")
    _reply(conn, 3, "interview", "2026-10-08 09:00:00")
    html = client.get("/p/alice/applied").text
    assert "Application received" not in html and "Looks like: Interview" in html, "invite outranks the ack"
    assert _state(conn, ack2) == "pending", "hidden, not decided"


# --- CLI ---------------------------------------------------------------------------------


@pytest.fixture
def cli_rig(tmp_path, monkeypatch, applied, conn):
    prof = Profile(name="alice", dir=tmp_path / "profiles" / "alice")
    prof.dir.mkdir(parents=True)
    # the CLI opens the profile's own DB: put the fixture's data there
    c = db.connect(prof.db_path)
    db.migrate(c)
    for r in conn.execute("SELECT * FROM postings"):
        c.execute(
            "INSERT INTO postings (id, source, external_id, dedupe_hash, status, company, title, apply_url)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                r["id"],
                r["source"],
                r["external_id"],
                r["dedupe_hash"],
                r["status"],
                r["company"],
                r["title"],
                r["apply_url"],
            ),
        )
    for pid in applied[:2]:
        reviews.mark_applied(c, pid, "alice", "2026-10-01")
    monkeypatch.setattr(cli, "_profile", lambda ctx: prof)
    for k in ("IMAP_HOST", "IMAP_USER", "IMAP_PASSWORD"):  # prof.env() falls back to the process env
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "settings.yaml").write_text(f"vault_path: {tmp_path / 'vault'}\n")
    monkeypatch.setenv("JOBBOT_SETTINGS", str(tmp_path / "settings.yaml"))
    return prof, c


def _invoke(*args):
    from typer.testing import CliRunner

    return CliRunner().invoke(cli.app, ["inbox", *args])


def test_cli_without_creds_logs_one_line_and_skips(cli_rig):
    res = _invoke("sync")
    assert res.exit_code == 0 and "skipped - no IMAP credentials" in res.output
    assert res.output.count("\n") == 1


def test_cli_dry_run_prints_matches_without_bodies(cli_rig, monkeypatch):
    prof, c = cli_rig
    (prof.dir / ".env").write_text("IMAP_USER=bot@example.com\nIMAP_PASSWORD=pw\n")
    monkeypatch.setattr(replies, "_ssl", FakeIMAP([f for f in INBOX if f[0] != "ambiguous_greenhouse.eml"]))
    res = _invoke("sync", "--dry-run")
    assert res.exit_code == 0, res.output
    assert "rejected" in res.output and "tier0" in res.output and "Senior Backend Engineer" in res.output
    assert "Update on your application to Acme" in res.output, "the subject is printed"
    assert "move forward with other candidates" not in res.output and "calendly" not in res.output, (
        "no bodies"
    )
    assert "(dry run) scanned=7 new=6" in res.output and "dropped=1" in res.output
    assert c.execute("SELECT COUNT(*) FROM replies").fetchone()[0] == 0
    res = _invoke("sync")
    assert "scanned=7 new=6" in res.output and c.execute("SELECT COUNT(*) FROM replies").fetchone()[0] == 6


def test_cli_login_failure_is_a_message_and_exit_1(cli_rig, monkeypatch):
    prof, _ = cli_rig
    (prof.dir / ".env").write_text("IMAP_USER=bot@example.com\nIMAP_PASSWORD=wrong\n")
    monkeypatch.setattr(replies, "_ssl", FakeIMAP())
    res = _invoke("sync")
    assert res.exit_code == 1 and "failed - OSError" in res.output and "wrong" not in res.output


def test_the_run_stage_never_fails_the_run_and_logs_counts_only(cli_rig, monkeypatch, capsys):
    prof, c = cli_rig
    (prof.dir / ".env").write_text("IMAP_USER=bot@example.com\nIMAP_PASSWORD=pw\n")

    def down(host):
        raise OSError("network is unreachable")

    monkeypatch.setattr(replies, "_ssl", down)
    cli._inbox_stage(prof, c, never_router)  # returns, does not raise
    assert "inbox: failed - OSError: network is unreachable" in capsys.readouterr().out
    monkeypatch.setattr(replies, "_ssl", FakeIMAP([f for f in INBOX if f[0] != "ambiguous_greenhouse.eml"]))
    cli._inbox_stage(prof, c, never_router)
    out = capsys.readouterr().out
    assert "[alice] inbox: scanned=7 new=6" in out and "Update on your" not in out, "no per-message lines"
