"""P4 reply tracking: read the profile's bot inbox, recognise rejection / interview /
acknowledgement emails about postings already applied to, and *suggest* a status change on the
dashboard. Nothing here ever changes a posting's status - accepting a suggestion is a click
(`decide`), and writes exactly the `reviews` row the Applied page's status dropdown writes.

Read-only on the mailbox (jobbot/apply/inbox.py: INBOX selected read-only, BODY.PEEK, nothing
marked read) and no message body is ever logged. Tier 0 first: the regex phrase sets decide
almost every ack / rejection / invite; only a message they can't decide (no phrase, or both a
rejection and an interview phrase) goes to the router task `classify_reply`, which sees the
subject + the first 1,500 characters of plain text and nothing else. Mail that matches no
applied posting is dropped and never stored.
"""

from __future__ import annotations

import imaplib
import logging
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel

from jobbot import reviews
from jobbot.apply import inbox
from jobbot.models.router import LOW_CONFIDENCE, NeedsHuman, Router
from jobbot.salary.base import company_slug_candidates

log = logging.getLogger("jobbot.replies")

# ATS mail we read (the code-reader's allowlist) plus Workday, which sends status mail too.
REPLY_ATS_DOMAINS = (*inbox.ATS_EMAIL_DOMAINS, "myworkday.com", "workday.com")
# Hosts that are somebody else's careers / job-board site: not evidence of the company's own domain.
_THIRD_PARTY_HOSTS = (
    *REPLY_ATS_DOMAINS, "myworkdayjobs.com", "myworkdaysite.com", "smartrecruiters.com", "workable.com",
    "bamboohr.com", "icims.com", "jobvite.com", "linkedin.com", "indeed.com", "adzuna.com",
)  # fmt: skip

KINDS = ("rejected", "interview", "received", "other")
# What accepting a suggestion sets on the posting (reviews.APPLICATION_STATUSES). `received`
# changes nothing: the posting is already "applied"; the chip only says the application landed.
STATUS_FOR_KIND = {"rejected": "rejected", "interview": "interview"}
LABEL = {"rejected": "Rejected", "interview": "Interview", "received": "Application received"}

FIRST_SYNC_CAP_DAYS = 60
SCAN_CHARS = 4000  # how much of the body Tier 0 reads
MATCH_CHARS = 3000  # how much of the body the company name is searched in
MODEL_CHARS = 1500  # what the model sees of the body
SNIPPET_CHARS = 200
IMAP_TIMEOUT = 30  # seconds; imaplib has none by default and `jobbot run` must never hang on it


# --- Tier 0: phrase sets -----------------------------------------------------------------
def _p(*pats: str) -> list[re.Pattern]:
    return [re.compile(p, re.I) for p in pats]


# Precision over recall: a phrase we miss falls through to the model, a wrong answer reaches the
# dashboard. Sentences with a conditional ("if selected we will schedule an interview", "should
# we decide not to proceed") are skipped for every kind - acknowledgement boilerplate is full of them.
REJECT = _p(
    r"\bregret to (?:inform|tell|let)\b",
    r"(?:\bnot|n't) (?:be )?(?:moving|proceeding|going|continuing|advancing) (?:forward|ahead|further|on)\b",
    r"\b(?:decided|chosen|chose|opted|elected) to (?:move|proceed|pursue|go|continue|advance)\b[^.]{0,40}\b(?:other|another|different)\b",
    r"\b(?:decided|chosen|chose|opted|elected) not to (?:move|proceed|advance|continue|pursue|extend)\b",
    r"\b(?:move|moving|proceed|proceeding|pursue|pursuing|go|going) (?:forward )?with (?:other|another|different) (?:candidate|applicant)",
    r"\bnot (?:been )?selected\b",
    r"\bno longer (?:being )?(?:considered|under consideration)\b",
    r"\b(?:position|role|opening|job) (?:has|have|had|was|is) (?:already )?(?:been )?(?:filled|closed)\b",
    r"\b(?:unable|not able) to (?:offer|extend|move forward|proceed|advance|continue)\b",
    r"\bnot (?:be )?(?:a |the )?(?:right |good |strong |best )?(?:fit|match)\b",
)
WEAK_REJECT = _p(r"\bunfortunately\b")  # also in "we can't reply to everyone" boilerplate: model decides
INTERVIEW = _p(
    r"\b(?:schedule|scheduling|set up|setting up|arrange|arranging|book|booking)\b[^.]{0,40}\b(?:interview|call|conversation|chat|phone screen|screen|video|meeting|time to (?:talk|speak|chat|connect|meet))",
    r"\binvit\w+ you to\b[^.]{0,40}\b(?:interview|call|chat|speak|talk|meet|next (?:round|stage|step)|phone screen|on-?site|assessment|take-home|coding|technical)",
    r"(?:\bwould|'d) (?:like|love) to (?:speak|talk|chat|meet|connect|invite|interview|schedule|set up|move you|advance you|learn more about you|get to know you|discuss)\b",
    r"\binterview (?:invitation|invite|request|confirmation|scheduled)\b",
    r"\binterview (?:is|has been) (?:scheduled|confirmed)\b",
    r"\byour availability\b",
    r"\b(?:advance|advancing|move|moving|proceed|proceeding) (?:you |your application |your candidacy )?(?:forward )?(?:to|in|into|with) the next (?:round|stage|step|phase)\b",
)
_SCHED_LINK = re.compile(
    r"calendly\.com|goodtime\.io|savvycal\.com|chilipiper\.com|cal\.com/|hubspot\.com/meetings", re.I
)
RECEIVED = _p(
    r"\b(?:received|got) your (?:application|resume|cv)\b",
    r"\bthank(?:s| you) for (?:applying|your application|submitting|your interest|taking the time to apply|your recent application)\b",
    r"\b(?:application|submission) (?:has been |was |is )?(?:successfully )?(?:received|submitted|completed)\b",
    r"\bwe(?:'ve| have)? (?:just )?received your\b",
    r"\bapplication confirmation\b",
)
OTHER = _p(
    r"\b(?:security|verification|confirmation|one-time|login|sign-?in|access) code\b",
    r"\bverify your (?:email|e-mail|account|address)\b",
    r"\b(?:reset|change) your password\b|\bpassword reset\b",
)
_CONDITIONAL = re.compile(r"\b(?:if|should|in case|in the event|unless)\b", re.I)
_NEGATION = re.compile(r"\b(?:not|n't|unable|no longer|cannot|can't)\b", re.I)
_URL = re.compile(r"https?://\S+")


def _clean(text: str) -> str:
    """Plain text for snippets and the model: URLs gone, whitespace collapsed."""
    return " ".join(_URL.sub(" ", text).split())


def _sentences(text: str) -> list[str]:
    """Split at sentence punctuation and blank lines; a hard-wrapped line break is not a boundary."""
    text = _URL.sub(" ", text.replace("’", "'"))
    return [" ".join(s.split()) for s in re.split(r"(?<=[.!?])\s+|\n\s*\n", text) if s.strip()]


def _hit(patterns: list[re.Pattern], sentences: list[str], *, skip_negated: bool = False) -> bool:
    for s in sentences:
        if _CONDITIONAL.search(s):
            continue
        for p in patterns:
            m = p.search(s)
            if m and not (skip_negated and _NEGATION.search(s[: m.start()])):
                return True
    return False


def classify_tier0(subject: str, text: str) -> str | None:
    """rejected | interview | received | other, or None when Tier 0 can't decide: both a
    rejection and an interview phrase, only the weak "unfortunately", or no phrase at all."""
    raw = f"{subject}\n\n{text[:SCAN_CHARS]}"
    sents = _sentences(raw)
    rej = _hit(REJECT, sents)
    itv = _hit(INTERVIEW, sents, skip_negated=True) or bool(_SCHED_LINK.search(raw))
    if rej and itv:
        return None
    if rej:
        return "rejected"
    if itv:
        return "interview"
    if _hit(OTHER, sents):
        return "other"
    if _hit(WEAK_REJECT, sents):
        return None
    if _hit(RECEIVED, sents):
        return "received"
    return None


# --- Tier 1/2: the router's classify_reply ------------------------------------------------
class ReplyClass(BaseModel):
    kind: Literal["rejected", "interview", "received", "other"]
    confidence: float


@dataclass
class Verdict:
    kind: str
    source: str  # tier0 | model
    model: str | None = None
    prompt_version: int | None = None


def classify(mail: inbox.Mail, router_factory: Callable[[], Router]) -> Verdict:
    """Tier 0, then the router. Raises NeedsHuman / KeyError when the ladder can't answer
    (no model loaded, no classify_reply ladder or prompt); the caller leaves the message alone."""
    kind = classify_tier0(mail.subject, mail.text)
    if kind:
        return Verdict(kind, "tier0")
    payload = {"subject": mail.subject[:200], "reply_text": _clean(mail.text)[:MODEL_CHARS]}
    res = router_factory().run("classify_reply", payload, ReplyClass)
    kind = res.data.kind if res.data.confidence >= LOW_CONFIDENCE else "other"
    return Verdict(kind, "model", res.model, res.prompt_version)


# --- matching a message to an applied posting ---------------------------------------------
@dataclass
class Applied:
    posting_id: int
    company: str
    title: str
    words: str  # company name, lower-case words, legal suffix stripped ("acme robotics")
    compact: str  # the same without spaces ("acmerobotics")
    apply_label: str  # registrable label of the posting's own (non-ATS) host, "" if none
    norm_title: str
    applied_on: date | None


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower().replace("'", "").replace("’", "")).strip()


def _has(hay: str, needle: str) -> bool:
    return bool(needle) and f" {needle} " in f" {hay} "


def _label(host: str) -> str:
    """The registrable label: mail.acme.com -> acme, careers.acme.co.uk -> acme."""
    parts = (host or "").lower().rstrip(".").split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("co", "com", "org", "net", "ac", "gov"):
        return parts[-3]
    return parts[-2] if len(parts) >= 2 else parts[0]


def _date(s: str | None) -> date | None:
    try:
        return date.fromisoformat((s or "")[:10])
    except ValueError:
        return None


def applied_postings(conn: sqlite3.Connection, profile: str) -> list[Applied]:
    """Postings the user has applied to: latest review action `applied`, or an application the
    bot submitted / confirmed."""
    when: dict[int, date | None] = {
        pid: _date(s.applied_at) for pid, s in reviews.load_states(conn, profile).items() if s.applied
    }
    for pid, at in conn.execute(
        "SELECT posting_id, submitted_at FROM applications WHERE status IN ('submitted', 'confirmed')"
    ):
        when.setdefault(pid, _date(at))
    if not when:
        return []
    ids = list(when)
    rows = conn.execute(
        f"SELECT id, company, title, apply_url, url FROM postings WHERE id IN ({','.join('?' * len(ids))})",
        ids,
    ).fetchall()
    out = []
    for r in rows:
        cands = company_slug_candidates(r["company"] or "")
        if not cands:
            continue
        host = (urlparse(r["apply_url"] or r["url"] or "").hostname or "").lower()
        own = bool(host) and not inbox.domain_allowed(host, _THIRD_PARTY_HOSTS)
        out.append(
            Applied(
                r["id"], r["company"], r["title"] or "", " ".join(cands[-1].replace("-", " ").split()),
                cands[0], _label(host) if own else "", _norm(r["title"] or ""), when[r["id"]],
            )
        )  # fmt: skip
    return out


def match(mail: inbox.Mail, applied: list[Applied], received: date) -> Applied | None:
    """The applied posting this message is about, or None (the message is then dropped).
    ATS sender (Greenhouse / Lever / Ashby / Workday): the company is named in the display name,
    else the subject, else (names of 4+ letters) the body. Any other sender: the company's own
    domain (its name, or its posting's host) or its name in the display name. Several postings
    at one company: the one whose title appears in the mail, else the latest applied before the
    mail arrived."""
    ats = inbox.domain_allowed(mail.domain, REPLY_ATS_DOMAINS)
    name, subj = _norm(mail.sender_name), _norm(mail.subject)
    body = _norm(mail.text[:MATCH_CHARS])
    label = _label(mail.domain)
    scored: list[tuple[int, Applied]] = []
    for a in applied:
        if ats:
            # ponytail: a body-only hit needs a 4+ letter name ("box" is in every email); an embedded
            # company id/slug in the ATS links would be a stronger signal if misses show up
            s = (
                3 if _has(name, a.words)
                else 2 if _has(subj, a.words)
                else 1 if len(a.compact) >= 4 and _has(body, a.words)
                else 0
            )  # fmt: skip
        else:
            s = 3 if (label and label in (a.compact, a.apply_label)) or _has(name, a.words) else 0
        if s:
            scored.append((s, a))
    if not scored:
        return None
    top = max(s for s, _ in scored)
    cands = [a for s, a in scored if s == top]
    longest = max(len(a.words) for a in cands)
    cands = [a for a in cands if len(a.words) == longest]
    if len({a.words for a in cands}) > 1:
        return None  # two different companies tie: can't tell which
    # a mail can't answer an application made after it arrived (a day of slack for time zones)
    eligible = [a for a in cands if a.applied_on is None or a.applied_on <= received + timedelta(days=1)]
    if not eligible:
        return None
    titled = [a for a in eligible if _has(subj, a.norm_title) or _has(body, a.norm_title)]
    pool = titled or eligible
    return max(
        pool, key=lambda a: (len(a.norm_title) if titled else 0, a.applied_on or date.min, a.posting_id)
    )


# --- sync ---------------------------------------------------------------------------------
@dataclass
class Match:
    posting_id: int
    company: str
    title: str
    sender: str
    subject: str
    received_at: str
    kind: str  # rejected | interview | received | other | ? (couldn't classify)
    source: str  # tier0 | model | unclassified


@dataclass
class SyncResult:
    skipped: str = ""  # why the mailbox wasn't read at all
    scanned: int = 0  # messages read in the window
    known: int = 0  # already stored (same Message-ID)
    dropped: int = 0  # matched no applied posting
    unclassified: int = 0  # matched, but neither Tier 0 nor the model could classify
    matches: list[Match] = field(default_factory=list)  # new ones (stored unless dry-run)

    @property
    def by_kind(self) -> Counter:
        return Counter(m.kind for m in self.matches)

    @property
    def by_source(self) -> Counter:
        return Counter(m.source for m in self.matches)


def _ssl(host: str):
    return imaplib.IMAP4_SSL(host, timeout=IMAP_TIMEOUT)


def _stamp(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _since(conn: sqlite3.Connection, applied: list[Applied], days: int | None, now: datetime) -> datetime:
    """--days N wins; else the last complete sync (a day of slack: IMAP SINCE is day-granular);
    else the first sync: since the earliest application, at most 60 days back."""
    if days is not None:
        return now - timedelta(days=days)
    row = conn.execute("SELECT scanned_through FROM reply_sync").fetchone()
    if row:
        return datetime.fromisoformat(row[0]).replace(tzinfo=UTC) - timedelta(days=1)
    earliest = min((a.applied_on for a in applied if a.applied_on), default=now.date())
    return max(datetime.combine(earliest, time.min, UTC), now - timedelta(days=FIRST_SYNC_CAP_DAYS))


def sync(
    conn: sqlite3.Connection,
    profile: str,
    env: dict[str, str],
    router_factory: Callable[[], Router],
    *,
    days: int | None = None,
    dry_run: bool = False,
    imap_factory: Callable | None = None,
    now: datetime | None = None,
) -> SyncResult:
    """Read the inbox since the last sync, match, classify, store (unless dry_run). Re-running is
    idempotent (unique Message-ID). The window only moves forward after a sync in which every
    matched message was classified, so one that couldn't be (model down) is retried next time.
    IMAP / login errors propagate: the caller logs them."""
    now = now or datetime.now(UTC)
    res = SyncResult()
    applied = applied_postings(conn, profile)
    if not applied:
        res.skipped = "no applied postings to match"
        return res
    if inbox.creds(env) is None:
        res.skipped = "no IMAP credentials (IMAP_USER / IMAP_PASSWORD)"
        return res
    since = _since(conn, applied, days, now)
    with inbox.mailbox(env, imap_factory or _ssl) as m:
        typ, data = m.search(None, "SINCE", since.strftime("%d-%b-%Y"))
        ids = data[0].split() if typ == "OK" and data and data[0] else []
        # ponytail: fetches every message in the window; a header-only prefetch if the inbox gets big
        for mid in ids:
            typ, data = m.fetch(mid, "(INTERNALDATE BODY.PEEK[])")
            if typ != "OK" or not data or not isinstance(data[0], tuple):
                continue
            res.scanned += 1
            try:
                mail = inbox.parse(data[0][1])
            except Exception:  # noqa: BLE001 - one undecodable message must not stop the sync
                res.dropped += 1
                continue
            if conn.execute("SELECT 1 FROM replies WHERE message_id = ?", (mail.message_id,)).fetchone():
                res.known += 1
                continue
            when = inbox.arrived(data[0][0]) or now
            a = match(mail, applied, when.astimezone(UTC).date())
            if a is None:
                res.dropped += 1
                continue
            sender = f"{mail.sender_name} <{mail.sender}>" if mail.sender_name else mail.sender
            row = Match(
                a.posting_id, a.company, a.title, sender, mail.subject, _stamp(when), "?", "unclassified"
            )
            try:
                v = classify(mail, router_factory)
            except (NeedsHuman, KeyError) as e:
                log.warning("reply classification failed (%s); left for the next sync", type(e).__name__)
                res.unclassified += 1
                res.matches.append(row)
                continue
            row.kind, row.source = v.kind, v.source
            res.matches.append(row)
            if not dry_run:
                conn.execute(
                    "INSERT OR IGNORE INTO replies (message_id, posting_id, received_at, sender, subject,"
                    " snippet, kind, source, model, prompt_version, state)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        mail.message_id, a.posting_id, row.received_at, sender[:200], mail.subject[:200],
                        _clean(mail.text)[:SNIPPET_CHARS], v.kind, v.source, v.model, v.prompt_version,
                        "ignored" if v.kind == "other" else "pending",
                    ),
                )  # fmt: skip
    if not dry_run and not res.unclassified:
        conn.execute(
            "INSERT INTO reply_sync (id, scanned_through) VALUES (1, ?)"
            " ON CONFLICT(id) DO UPDATE SET scanned_through = excluded.scanned_through",
            (_stamp(now),),
        )
    return res


# --- the dashboard side -------------------------------------------------------------------
def suggestions(conn: sqlite3.Connection, posting_id: int, current_status: str | None) -> list[dict]:
    """Pending suggestions for one posting, newest first, as the card shows them. One that
    would set the status the posting already has is hidden; an acknowledgement is hidden while
    a rejection / interview is pending (the more informative one wins)."""
    out = []
    for r in conn.execute(
        "SELECT * FROM replies WHERE posting_id = ? AND state = 'pending' ORDER BY received_at DESC, id DESC",
        (posting_id,),
    ):
        status = STATUS_FOR_KIND.get(r["kind"])
        if status and status == current_status:
            continue
        name, addr = _split_sender(r["sender"])
        out.append({
            "id": r["id"], "kind": r["kind"], "label": LABEL[r["kind"]], "status": status,
            "sender": name or addr, "date": r["received_at"][:10], "subject": r["subject"],
            "snippet": r["snippet"],
        })  # fmt: skip
    if any(o["status"] for o in out):
        out = [o for o in out if o["status"]]
    return out


def _split_sender(sender: str) -> tuple[str, str]:
    m = re.fullmatch(r"(.*?)\s*<([^>]*)>", sender)
    return (m.group(1), m.group(2)) if m else ("", sender)


def decide(conn: sqlite3.Connection, reply_id: int, profile: str, accept: bool) -> int | None:
    """Accept or ignore a pending suggestion; returns its posting id, None for an unknown id.
    Accepting writes the same `reviews` row as the status dropdown (rejected / interview; an
    acknowledgement writes nothing) and ignores the older pending suggestions for that posting,
    which the new status supersedes. A second click on an already-decided one does nothing."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        r = conn.execute("SELECT * FROM replies WHERE id = ?", (reply_id,)).fetchone()
        if r is not None and r["state"] == "pending":
            conn.execute(
                "UPDATE replies SET state = ?, decided_at = datetime('now') WHERE id = ?",
                ("accepted" if accept else "ignored", reply_id),
            )
            status = STATUS_FOR_KIND.get(r["kind"])
            if accept and status:
                reviews.set_status(conn, r["posting_id"], profile, status)
                conn.execute(
                    "UPDATE replies SET state = 'ignored', decided_at = datetime('now')"
                    " WHERE posting_id = ? AND state = 'pending'"
                    " AND (received_at < ? OR (received_at = ? AND id < ?))",
                    (r["posting_id"], r["received_at"], r["received_at"], reply_id),
                )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return None if r is None else r["posting_id"]
