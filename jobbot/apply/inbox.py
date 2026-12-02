"""Read an emailed security code / verification link from the profile's dedicated bot inbox
(IMAP_HOST / IMAP_USER / IMAP_PASSWORD in profiles/<name>/.env). Kept tight on purpose:
only messages that arrived after the step started, only from ATS sender domains, BODY.PEEK
(nothing marked read), only a code or an allowlisted link is extracted, and no message body
is ever logged. stdlib imaplib + email, no dependency.

Also the shared mailbox plumbing (`creds`, `mailbox`, `parse`, `arrived`) that reply tracking
(jobbot/replies.py) reads the same inbox with."""

from __future__ import annotations

import email
import hashlib
import imaplib
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.utils import parseaddr
from html import unescape
from urllib.parse import urlparse

from jobbot.apply import Stop

# The one allowlist: sender domains we read mail from AND hosts we'll open a link on.
ATS_EMAIL_DOMAINS = ("greenhouse.io", "greenhouse-mail.io", "lever.co", "hire.lever.co", "ashbyhq.com")
POLL_SECONDS = 5
TIMEOUT_SECONDS = 180
DEFAULT_HOST = "imap.gmail.com"

_CODE_WORD = re.compile(r"\b(?:code|passcode|pin)\b", re.I)
_TOKEN = re.compile(r"\b[A-Za-z0-9]{4,10}\b")
_URL = re.compile(r"https?://[^\s\"'<>]+")


def domain_allowed(host: str, domains: tuple[str, ...] = ATS_EMAIL_DOMAINS) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in domains)


def extract_code(text: str) -> str | None:
    """First 4-10 char alphanumeric token containing a digit within ~200 chars after the
    word "code" ("...security code field on your application:\n\nXk9Lm2Qp")."""
    for m in _CODE_WORD.finditer(text):
        for tok in _TOKEN.findall(text[m.end() : m.end() + 200]):
            if any(c.isdigit() for c in tok):
                return tok
    return None


def extract_link(text: str) -> str | None:
    """First verification/confirmation link whose host is on the allowlist (tracking
    redirects on other hosts are deliberately not followed)."""
    for url in _URL.findall(text):
        url = unescape(url).rstrip(".,)")
        if domain_allowed(urlparse(url).hostname or "") and re.search(r"verif|confirm", url, re.I):
            return url
    return None


@dataclass
class Mail:
    message_id: str  # the Message-ID header, or a hash of from|subject|date when it's missing
    sender_name: str  # From display name ("" if none)
    sender: str  # From address
    domain: str  # lower-case domain of the From address
    subject: str
    text: str  # plain text (HTML mail: tags stripped, hrefs kept)


def parse(raw: bytes) -> Mail:
    msg = email.message_from_bytes(raw, policy=policy.default)
    name, addr = parseaddr(str(msg.get("From", "")))
    part = msg.get_body(preferencelist=("plain", "html"))
    text = part.get_content() if part is not None else ""
    if part is not None and part.get_content_type() == "text/html":
        # keep hrefs (the link may only be in an <a>), drop the rest of the markup
        text = re.sub(r"<a\s[^>]*href=[\"']([^\"']+)[\"'][^>]*>", r" \1 ", text, flags=re.I)
        text = unescape(re.sub(r"<[^>]+>", " ", text))
    subject = " ".join(str(msg.get("Subject", "")).split())
    mid = str(msg.get("Message-ID", "")).strip()
    if not mid:
        mid = "synthetic:" + hashlib.sha1(f"{addr}|{subject}|{msg.get('Date', '')}".encode()).hexdigest()
    return Mail(mid, name, addr, addr.rpartition("@")[2].lower(), subject, text)


def message_text(raw: bytes) -> tuple[str, str]:
    """(sender domain, plain text) of one RFC822 message."""
    m = parse(raw)
    return m.domain, m.text


@dataclass
class Found:
    code: str | None = None
    link: str | None = None


def creds(env: dict[str, str]) -> tuple[str, str, str] | None:
    host, user, pw = env.get("IMAP_HOST") or DEFAULT_HOST, env.get("IMAP_USER"), env.get("IMAP_PASSWORD")
    return (host, user, pw) if user and pw else None


@contextmanager
def mailbox(env: dict[str, str], imap_factory: Callable = imaplib.IMAP4_SSL) -> Iterator:
    """A logged-in INBOX, selected read-only (nothing is ever marked read); logs out on exit.
    Callers check `creds(env)` first."""
    c = creds(env)
    if c is None:
        raise ValueError("IMAP_USER / IMAP_PASSWORD not set")
    m = imap_factory(c[0])
    m.login(c[1], c[2])
    try:
        m.select("INBOX", readonly=True)
        yield m
    finally:
        try:
            m.logout()
        except Exception:  # noqa: BLE001
            pass


def arrived(fetch_prefix: bytes) -> datetime | None:
    """Arrival time (UTC) from the INTERNALDATE in the first part of a FETCH response."""
    t = imaplib.Internaldate2tuple(fetch_prefix)
    return None if t is None else datetime.fromtimestamp(time.mktime(t), UTC)


def test_login(env: dict[str, str], imap_factory: Callable = imaplib.IMAP4_SSL) -> str | None:
    """Login + SELECT INBOX only (dashboard "Test connection"). None if OK, else the error."""
    c = creds(env)
    if c is None:
        return "IMAP_USER / IMAP_PASSWORD not set"
    try:
        m = imap_factory(c[0])
        try:
            m.login(c[1], c[2])
            typ, _ = m.select("INBOX", readonly=True)
            return None if typ == "OK" else f"SELECT INBOX: {typ}"
        finally:
            try:
                m.logout()
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001 - shown to the user; imaplib errors never echo the password
        return f"{type(e).__name__}: {str(e)[:200]}"


def wait_for(
    env: dict[str, str],
    since: datetime,
    *,
    imap_factory: Callable = imaplib.IMAP4_SSL,
    sleep: Callable[[float], None] = time.sleep,
    timeout: float = TIMEOUT_SECONDS,
    poll: float = POLL_SECONDS,
) -> Found:
    """Poll the inbox until an ATS message that arrived after `since` yields a code or a
    verification link. Raises Stop(needs_human) on missing creds or timeout."""
    c = creds(env)
    if c is None:
        raise Stop(
            "needs_human",
            "email code needed but IMAP_USER/IMAP_PASSWORD aren't set - enter it in the open tab",
        )
    with mailbox(env, imap_factory) as m:
        waited = 0.0
        while True:
            found = _scan(m, since)
            if found:
                return found
            if waited >= timeout:
                raise Stop(
                    "needs_human", "no verification email within 3 min - enter the code in the open tab"
                )
            sleep(poll)
            waited += poll


def _scan(m, since: datetime) -> Found | None:
    day = since.strftime("%d-%b-%Y")
    ids: list[bytes] = []
    for dom in ATS_EMAIL_DOMAINS:
        typ, data = m.search(None, "SINCE", day, "FROM", f'"{dom}"')
        if typ == "OK" and data and data[0]:
            ids += data[0].split()
    for mid in sorted(set(ids), key=int, reverse=True):  # newest first
        typ, data = m.fetch(mid, "(INTERNALDATE BODY.PEEK[])")
        if typ != "OK" or not data or not isinstance(data[0], tuple):
            continue
        when = arrived(data[0][0])
        if when is None or when < since:
            continue
        sender_domain, text = message_text(data[0][1])
        if not domain_allowed(sender_domain):
            continue
        code, link = extract_code(text), extract_link(text)
        if code or link:
            return Found(code=code, link=link)
    return None
