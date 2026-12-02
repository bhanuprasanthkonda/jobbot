"""Bot-inbox reader: code/link extraction from fake .eml fixtures, the sender/link domain
allowlist, "only after the step started", BODY.PEEK, and the needs_human paths. A fake IMAP
server stands in for imaplib - no network."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from jobbot.apply import Stop, inbox

EML = Path(__file__).parent / "fixtures" / "apply" / "eml"
SINCE = datetime(2026, 10, 5, 12, 0, 0, tzinfo=UTC)
ENV = {"IMAP_HOST": "imap.example.com", "IMAP_USER": "bot@example.com", "IMAP_PASSWORD": "pw"}

OLD_CODE = (
    b"From: no-reply@greenhouse-mail.io\r\nSubject: code\r\nContent-Type: text/plain\r\n\r\n"
    b"Your security code is: Old1Code\r\n"
)


class FakeIMAP:
    """Just enough of imaplib.IMAP4_SSL: messages = [(INTERNALDATE string, raw bytes)]."""

    def __init__(self, messages):
        self.messages = messages
        self.fetched: list[str] = []
        self.readonly = None

    def __call__(self, host):
        self.host = host
        return self

    def login(self, user, pw):
        if pw != "pw":
            raise OSError("[AUTHENTICATIONFAILED] Invalid credentials")

    def select(self, box, readonly=False):
        self.readonly = readonly
        return "OK", [b"3"]

    def search(self, charset, *criteria):
        dom = criteria[-1].strip('"')
        ids = [
            str(i + 1).encode()
            for i, (_, raw) in enumerate(self.messages)
            if dom in raw.split(b"\n", 1)[0].decode()
        ]
        return "OK", [b" ".join(ids)]

    def fetch(self, mid, spec):
        self.fetched.append(spec)
        date, raw = self.messages[int(mid) - 1]
        return "OK", [(f'{int(mid)} (INTERNALDATE "{date}" BODY[] {{{len(raw)}}}'.encode(), raw), b")"]

    def logout(self):
        pass


def _msg(name: str) -> bytes:
    return (EML / name).read_bytes()


def test_domain_allowlist():
    assert inbox.domain_allowed("greenhouse.io")
    assert inbox.domain_allowed("us.greenhouse-mail.io")
    assert inbox.domain_allowed("jobs.ashbyhq.com")
    assert not inbox.domain_allowed("greenhouse.io.evil.example")
    assert not inbox.domain_allowed("evilgreenhouse.io")
    assert not inbox.domain_allowed("")


def test_extract_code_and_link_from_eml():
    dom, text = inbox.message_text(_msg("greenhouse_code.eml"))
    assert dom == "us.greenhouse-mail.io" and inbox.extract_code(text) == "Xk9Lm2Qp"
    dom, text = inbox.message_text(_msg("ashby_link.eml"))
    assert dom == "ashbyhq.com"
    assert inbox.extract_link(text) == "https://jobs.ashbyhq.com/verify-email?token=t0k3n&app=1"
    _, text = inbox.message_text(_msg("phish_code.eml"))
    assert inbox.extract_link(text) is None, "link host not on the allowlist"


def test_wait_for_reads_only_new_allowlisted_mail_with_peek():
    fake = FakeIMAP([
        ("05-Oct-2026 11:00:00 +0000", OLD_CODE),  # before the step started
        ("05-Oct-2026 12:00:45 +0000", _msg("phish_code.eml")),  # newer, but not an ATS sender
        ("05-Oct-2026 12:00:30 +0000", _msg("greenhouse_code.eml")),
    ])  # fmt: skip
    found = inbox.wait_for(ENV, SINCE, imap_factory=fake, sleep=lambda s: None)
    assert found.code == "Xk9Lm2Qp"
    assert fake.readonly is True
    assert fake.fetched and all("BODY.PEEK[]" in s for s in fake.fetched)


def test_wait_for_follows_nothing_but_returns_allowlisted_link():
    fake = FakeIMAP([("05-Oct-2026 12:01:00 +0000", _msg("ashby_link.eml"))])
    found = inbox.wait_for(ENV, SINCE, imap_factory=fake, sleep=lambda s: None)
    assert found.code is None and found.link.startswith("https://jobs.ashbyhq.com/verify-email")


def test_wait_for_times_out_to_needs_human():
    fake = FakeIMAP([("05-Oct-2026 11:00:00 +0000", OLD_CODE)])
    slept: list[float] = []
    with pytest.raises(Stop) as e:
        inbox.wait_for(ENV, SINCE, imap_factory=fake, sleep=slept.append)
    assert e.value.status == "needs_human" and sum(slept) >= 180 and set(slept) == {5}


def test_missing_creds_is_needs_human_only_when_asked():
    with pytest.raises(Stop, match="IMAP_USER"):
        inbox.wait_for({}, SINCE, imap_factory=FakeIMAP([]))
    assert inbox.test_login({}) == "IMAP_USER / IMAP_PASSWORD not set"


def test_test_login():
    assert inbox.test_login(ENV, imap_factory=FakeIMAP([])) is None
    err = inbox.test_login(ENV | {"IMAP_PASSWORD": "nope"}, imap_factory=FakeIMAP([]))
    assert "AUTHENTICATIONFAILED" in err and "nope" not in err
