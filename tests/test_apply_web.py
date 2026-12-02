"""Dashboard side of apply-with-bot: the Apply popover (email prefill / missing / mismatch
warning), the CSRF'd approve/confirm/cancel/edit POSTs, server-side email validation, the
read-only status poll, receipts, and Settings → Bot email (.env + profile.md writes)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobbot import apply
from jobbot.apply import inbox
from jobbot.config import Settings
from jobbot.web.app import create_app
from tests.test_web import _make_profile


@pytest.fixture
def web(tmp_path: Path):
    profiles = tmp_path / "profiles"
    prof = _make_profile(profiles, "alice")
    (prof.dir / "profile.md").write_text(
        "## Identity\n- Full name: Alice Example\n- Email: alice.bot@example.com\n"
    )
    (prof.dir / ".env").write_text("# mine\nOMLX_API_KEY=k\nIMAP_USER=alice.bot@example.com\n")
    from jobbot import db

    conn = db.connect(prof.db_path)
    conn.execute("UPDATE postings SET ats_type = 'greenhouse' WHERE id = 1")
    conn.execute("INSERT INTO companies (name, ats_type, ats_slug) VALUES ('Acme', 'greenhouse', 'acme')")
    app = create_app(Settings(vault_path=tmp_path / "vault", port=8787), profiles_dir=profiles)
    started: list[str] = []
    app.state.start_worker = lambda p: started.append(p.name)
    client = TestClient(app)
    client.headers["X-CSRF-Token"] = app.state.csrf_token
    return client, conn, prof, started


def test_queue_card_has_apply_popover_prefilled(web):
    client, *_ = web
    html = client.get("/p/alice/queue").text
    assert "Apply with bot" in html
    assert "Enter an email that should be used for the application" in html
    assert 'value="alice.bot@example.com"' in html
    assert 'class="imap-warn small warn" hidden' in html, "same as IMAP_USER: no warning"


def test_popover_warns_on_mismatch_and_blocks_without_email(web):
    client, _, prof, _ = web
    (prof.dir / ".env").write_text("IMAP_USER=other@example.com\n")
    html = client.get("/p/alice/queue").text
    assert "The bot can only read codes sent to other@example.com" in html
    assert 'class="imap-warn small warn" hidden' not in html
    (prof.dir / "profile.md").write_text("## Identity\n- Email:\n")
    html = client.get("/p/alice/queue").text
    assert "No bot email set up — add one in" in html and "/p/alice/settings#bot-email" in html
    assert 'class="btn-primary" disabled>Start' in html


def test_unsupported_and_experimental_postings(web):
    client, conn, *_ = web
    conn.execute("UPDATE postings SET ats_type = 'workday' WHERE id = 1")
    html = client.get("/p/alice/queue").text
    assert "Bot can't apply here yet" in html and "Apply with bot" not in html
    assert client.post("/p/alice/postings/1/apply", data={"email": "a@example.com"}).status_code == 422
    conn.execute("UPDATE postings SET ats_type = NULL WHERE id = 1")  # acme.example.com apply link
    assert "Try with bot (experimental)" in client.get("/p/alice/queue").text


def test_apply_post_needs_csrf_and_a_valid_email(web):
    client, conn, _, started = web
    assert (
        client.post(
            "/p/alice/postings/1/apply", data={"email": "a@b.co"}, headers={"X-CSRF-Token": ""}
        ).status_code
        == 403
    )
    r = client.post("/p/alice/postings/1/apply", data={"email": "not-an-email"})
    assert r.status_code == 422 and "look like an email address" in r.text
    assert apply.get(conn, 1) is None and started == []


def test_apply_post_approves_with_that_email_and_starts_worker(web):
    client, conn, _, started = web
    r = client.post("/p/alice/postings/1/apply", data={"email": " typed@example.com "})
    assert r.status_code == 200 and "Queued for the bot" in r.text and 'hx-trigger="every 3s"' in r.text
    row = apply.get(conn, 1)
    assert (row["status"], row["email"]) == ("approved", "typed@example.com") and started == ["alice"]
    assert client.post("/p/alice/postings/1/apply", data={"email": "x@example.com"}).status_code == 409


def test_status_poll_is_read_only(web):
    client, conn, *_ = web
    assert "Apply with bot" in client.get("/p/alice/apply-status/1").text
    assert apply.get(conn, 1) is None


def test_ready_confirm_cancel_and_edit_drafts(web):
    client, conn, *_ = web
    apply.approve(conn, 1, "a@example.com")
    apply.claim_next(conn)
    apply.transition(conn, 1, ("filling",), "awaiting_final_confirm")
    d = {
        "key": "q",
        "sel": "s",
        "question": "Why Acme?",
        "draft": "Draft.",
        "final": "Draft.",
        "written": "Draft.",
    }
    apply.save_drafts(conn, 1, [d])
    html = client.get("/p/alice/apply-status/1").text
    assert (
        "Confirm submit" in html
        and "pre_submit.png" in html
        and "Why Acme?" in html
        and "Draft.</textarea>" in html
    )
    assert "every 3s" not in html, "no polling while the human may be typing"

    html = client.post("/p/alice/postings/1/apply/answers", data={"final_0": "Draft, plus mine."}).text
    assert apply.drafts(apply.get(conn, 1))[0]["final"] == "Draft, plus mine."
    assert (
        "writing your edits into the form" in html
        and "every 3s" in html
        and "disabled>Confirm submit" in html
    )

    assert client.post("/p/alice/postings/1/apply/confirm").status_code == 200
    assert apply.get(conn, 1)["status"] == "confirmed"
    assert "nothing waiting" in client.post("/p/alice/postings/1/apply/confirm").text
    apply.transition(conn, 1, ("confirmed",), "awaiting_final_confirm")
    client.post("/p/alice/postings/1/apply/cancel")
    assert apply.get(conn, 1)["status"] == "cancelled"


def test_needs_human_shows_reason_and_retry(web):
    client, conn, *_ = web
    apply.approve(conn, 1, "a@example.com")
    apply.transition(conn, 1, ("approved",), "needs_human", "captcha - finish in the open tab")
    html = client.get("/p/alice/queue").text
    assert "Needs you: captcha - finish in the open tab" in html and "Retry with bot" in html


def test_receipts_whitelist(web):
    client, _, prof, _ = web
    d = apply.receipts_dir(prof.data_dir, 1)
    (d / "pre_submit.png").write_bytes(b"\x89PNG")
    assert client.get("/p/alice/receipts/1/pre_submit.png").content == b"\x89PNG"
    (d / "secret.txt").write_text("no")
    assert client.get("/p/alice/receipts/1/secret.txt").status_code == 404


def test_settings_bot_email_writes_env_and_profile_never_echoes_password(web):
    client, _, prof, _ = web
    assert "not set" in client.get("/p/alice/settings").text
    r = client.post(
        "/p/alice/settings/bot-email",
        data={
            "email": "new.bot@example.com",
            "imap_host": "imap.gmail.com",
            "imap_user": "new.bot@example.com",
            "imap_password": "abcd efgh ijkl mnop",
        },
    )
    assert r.status_code == 200 and "saved ✓" in r.text and "abcd" not in r.text
    env = (prof.dir / ".env").read_text()
    assert env.startswith("# mine\nOMLX_API_KEY=k\n")
    assert "IMAP_USER=new.bot@example.com" in env and "IMAP_PASSWORD=abcdefghijklmnop" in env
    assert "- Email: new.bot@example.com" in (prof.dir / "profile.md").read_text()
    # blank password keeps the saved one
    client.post(
        "/p/alice/settings/bot-email",
        data={"email": "new.bot@example.com", "imap_user": "new.bot@example.com"},
    )
    assert "IMAP_PASSWORD=abcdefghijklmnop" in (prof.dir / ".env").read_text()
    bad = client.post("/p/alice/settings/bot-email", data={"email": "nope"})
    assert bad.status_code == 422 and "an email address" in bad.text


def test_settings_test_connection(web, monkeypatch):
    client, *_ = web
    monkeypatch.setattr(inbox, "test_login", lambda env: None)
    assert "connected" in client.post("/p/alice/settings/bot-email/test").text
    monkeypatch.setattr(inbox, "test_login", lambda env: "OSError: <bad>")
    assert "OSError: &lt;bad&gt;" in client.post("/p/alice/settings/bot-email/test").text


def test_ready_card_lists_fields_and_consent_questions(web):
    client, conn, *_ = web
    apply.approve(conn, 1, "a@example.com")
    apply.claim_next(conn)
    fields = [
        {"label": "Current Company", "value": "Acme", "source": "profile", "required": True, "flag": False},
        {"label": "My pronouns are", "value": "", "required": False, "flag": True,
         "source": "cleared by the bot - held “I use he/him pronouns.”, not typed by the bot"},
        {"label": "By agreeing here", "value": "", "source": "you must answer this yourself",
         "required": True, "flag": True},
    ]  # fmt: skip
    apply.save_answers(
        conn, 1, fields=fields, human=["By agreeing here: I agree to the Arbitration Agreement"]
    )
    apply.transition(conn, 1, ("filling",), "awaiting_final_confirm")
    html = client.get("/p/alice/apply-status/1").text
    assert "You must answer these yourself in the bot's browser window:" in html
    assert "<li>By agreeing here: I agree to the Arbitration Agreement</li>" in html
    assert "What's in the form now (3 fields)" in html
    assert "<td>Acme</td><td>profile</td>" in html and 'class="flag"' in html
    assert "I use he/him pronouns." in html and "Confirm submit" in html
    apply.confirm(conn, 1)  # the worker finds the box still unticked and hands it back
    apply.transition(conn, 1, ("confirmed",), "awaiting_final_confirm", "Still unanswered: By agreeing here")
    html = client.get("/p/alice/apply-status/1").text
    assert "Still unanswered: By agreeing here" in html and "Confirm submit" in html


def test_needs_human_card_shows_the_full_reason_and_fields(web):
    client, conn, *_ = web
    apply.approve(conn, 1, "a@example.com")
    long_reason = "no profile answer for 5 required: Current Company; Current Title; " + "x" * 300 + " END"
    apply.save_answers(conn, 1, fields=[{"label": "Current Title", "value": "", "source": "no answer",
                                         "required": True, "flag": True}])  # fmt: skip
    apply.transition(conn, 1, ("approved",), "needs_human", long_reason)
    html = client.get("/p/alice/queue").text
    assert long_reason in html and "What's in the form now (1 field)" in html


# --- 2026-10-06 hand-off: the site-wide "the bot needs you" pop-up --------------------------


def _snapshot(conn) -> list:
    return [tuple(r) for r in conn.execute("SELECT * FROM applications")] + [
        tuple(r) for r in conn.execute("SELECT * FROM reviews")
    ]


def test_attention_endpoint_lists_what_needs_you_and_changes_nothing(web):
    client, conn, *_ = web
    assert client.get("/p/alice/apply/attention").json() == {"items": []}
    apply.approve(conn, 1, "a@example.com")
    apply.claim_next(conn)
    apply.transition(conn, 1, ("filling",), "needs_human", "no profile answer for 1 required: Years")
    apply.save_answers(conn, 1, help=[{"label": "Years of Go", "why": "no profile answer", "draft": False}])
    before = _snapshot(conn)
    r = client.get("/p/alice/apply/attention", headers={"X-CSRF-Token": ""})  # a GET: no token needed
    assert r.status_code == 200 and _snapshot(conn) == before, "read-only"
    (a,) = r.json()["items"]
    assert (a["id"], a["company"], a["title"], a["status"], a["ready"]) == (
        1, "Acme", "Senior Backend Engineer", "needs_human", False,
    )  # fmt: skip
    assert a["items"] == ["Years of Go — no profile answer"] and a["url"] == "/p/alice/job/1"
    key = a["key"]
    assert client.get("/p/alice/apply/attention").json()["items"][0]["key"] == key, "stable while unchanged"

    # Retry -> filling -> Ready with nothing left: a new state, a new key, "ready"
    apply.approve(conn, 1, "a@example.com")
    apply.claim_next(conn)
    apply.transition(conn, 1, ("filling",), "awaiting_final_confirm")
    apply.save_answers(conn, 1, help=[])
    (a,) = client.get("/p/alice/apply/attention").json()["items"]
    assert a["ready"] and a["items"] == [] and a["key"] != key
    apply.confirm(conn, 1)
    assert client.get("/p/alice/apply/attention").json() == {"items": []}


def test_card_shows_the_handoff(web):
    client, conn, *_ = web
    apply.approve(conn, 1, "a@example.com")
    apply.claim_next(conn)
    apply.transition(conn, 1, ("filling",), "needs_human", "captcha - finish in the open tab")
    apply.save_answers(
        conn, 1, help=[{"label": "Captcha", "why": "captcha - solve it in this window", "draft": False}]
    )
    html = client.get("/p/alice/apply-status/1").text
    assert "In the bot's browser window (marked in amber):" in html
    assert "Captcha — captcha - solve it in this window" in html
    conn.execute(
        "UPDATE applications SET status = 'submitted', error = ? WHERE posting_id = 1",
        ("submitted by you in the bot window",),
    )
    html = client.get("/p/alice/apply-status/1").text
    assert "Submitted ✓" in html and "submitted by you in the bot window" in html
    conn.execute(
        "UPDATE applications SET status = 'awaiting_final_confirm', error = NULL WHERE posting_id = 1"
    )
    html = client.get("/p/alice/apply-status/1").text
    assert "one application at a time" in html


def test_every_page_loads_the_attention_poller(web):
    client, *_ = web
    js = client.get("/static/app.js").text
    assert "/apply/attention" in js and "role', 'alertdialog'" in js and "Escape" in js
    assert 'src="/static/app.js' in client.get("/p/alice/stats").text
