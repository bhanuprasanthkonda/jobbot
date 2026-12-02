"""FastAPI + Jinja + HTMX dashboard. One process serves every profile under profiles/<name>/
(one sqlite connection opened per request, closed at the end of it) - `/` is a profile picker,
everything else lives under `/p/<name>/...`.

Default (`jobbot serve`) binds 127.0.0.1 with no auth - it runs on your machine, not a website. Every
GET is read-only; every state change is a POST guarded by a CSRF token (a per-process random
value embedded in every page via `hx-headers` on <body> and required on every mutating
request - same-origin only, which is all the protection a local no-login tool needs). When
`settings.share` is on (`jobbot serve --share`, for Tailscale), a password gate middleware
(jobbot.web.auth) sits in front of every route except /login."""

from __future__ import annotations

import csv
import hashlib
import io
import os
import sqlite3
import time
from datetime import date, datetime
from html import escape
from pathlib import Path
from secrets import token_hex
from typing import Literal
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from jobbot import apply, companies, db, records, replies, reviews
from jobbot.apply import forms, inbox
from jobbot.config import (
    BROWSER_SOURCES,
    DEFAULT_SOURCES,
    PROFILES_DIR,
    VAULT_CONFIG_FILES,
    CriteriaConfig,
    LiveSettings,
    Profile,
    Settings,
    bucket_keys,
    config_path,
    effective_sources,
    init_profile,
    list_profiles,
    load_criteria_config,
    load_settings,
    save_criteria_config,
    set_env_keys,
    set_source_switch,
)
from jobbot.digest import _remote_label, salary_label, top_n  # reuse the digest's formatting
from jobbot.filter import parse_posted_at
from jobbot.models.prompts import PromptStore
from jobbot.salary import estimate_for, pay_value
from jobbot.salary.base import SalaryEstimate
from jobbot.schedule import schedule_hours
from jobbot.web import auth, profile_page


def start_worker(prof: Profile) -> None:
    from jobbot.apply.driver import start_worker as _start

    _start(prof)


TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

STATUSES = [
    "new", "rejected_filter", "filtered", "below_threshold", "queued",
    "score_failed", "skipped", "closed", "approved", "submitted",
]  # fmt: skip

# Every posting's *latest* score (scores are keyed by (posting_id, model, prompt_version), so
# a re-score under a new prompt version adds a row rather than replacing one - same MAX(rowid)
# idiom as jobbot/digest.py).
BASE_SQL = """
    SELECT p.*, s.fit, s.reasons, s.gaps
    FROM postings p
    LEFT JOIN scores s ON s.posting_id = p.id
        AND s.rowid = (SELECT MAX(rowid) FROM scores s2 WHERE s2.posting_id = p.id)
"""

TUNE_HINTS = {
    "too_senior": "Several 'too senior' dismissals — consider lowering the seniority ceiling.",
    "too_junior": "Several 'too junior' dismissals — consider raising the seniority floor.",
    "location": "Several location dismissals — check criteria.yaml's location/remote settings.",
    "salary": "Several salary dismissals — check salary_floor in criteria.yaml.",
    "company": "Several company dismissals — consider excluding them in criteria.yaml.",
}
TUNE_HINT_MIN_COUNT = 3


WORK_MODE = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}


def _fit_class(fit: int | None) -> str:
    if fit is None or fit < 60:
        return "fit-none"
    return "fit-strong" if fit >= 90 else ("fit-medium" if fit >= 75 else "fit-light")


def _age(posted_at: str | None) -> str:
    posted = parse_posted_at(posted_at)
    if posted is None:
        return "?"
    d = (date.today() - posted).days
    return "today" if d <= 0 else f"{d}d"


def _money(n: int | None) -> str:
    return f"${n / 1000:.0f}k" if n else "?"


def _estimate_chip(est: SalaryEstimate) -> dict:
    """The second salary chip (S7 cache). levels.fyi: range + TC/base, linked to the stored page.
    H-1B LCA fallback: the filings' median (the stored low/high is just median -/+ 10%), no link -
    it isn't levels.fyi data and has no page."""
    if est.source == "levels.fyi":
        total = est.kind == "total"
        return {
            "label": f"levels.fyi ~{_money(est.low)}–{_money(est.high)} {'TC' if total else 'base'}",
            "url": est.url,
            "tip": f"levels.fyi {'total comp' if total else 'base salary'} for this company and level",
        }
    return {
        "label": f"H-1B median ~{_money((est.low + est.high) // 2)}",
        "url": None,
        "tip": est.note or "from public H-1B LCA filings",
    }


def _salary_chip(row: sqlite3.Row, conn: sqlite3.Connection | None, salary_floor: int) -> dict:
    """label ("$140k–$160k"; "" when the posting lists nothing), est (second chip from the S7
    cache: {label, url, tip} or None - shown whether or not a salary is listed), below_floor
    (the listed max decides when there is one, else the estimate's high - advisory only)."""
    lo, hi = row["salary_min"], row["salary_max"]
    est = estimate_for(conn, row["id"]) if conn is not None else None
    chip = _estimate_chip(est) if est else None
    pay = pay_value(lo, hi, est)  # pay-first ranking key
    if lo or hi:
        label = _money(lo) if lo == hi else f"{_money(lo)}–{_money(hi)}"
        return {"label": label, "est": chip, "pay": pay,
                "below_floor": bool(salary_floor and (hi or lo) < salary_floor)}  # fmt: skip
    return {"label": "", "est": chip, "pay": pay,
            "below_floor": bool(est and salary_floor and est.high < salary_floor)}  # fmt: skip


RECEIPT_FILES = ("pre_submit.png", "post_submit.png", "needs_human.png", "failed.png", "dry_run.png")


def _apply_state(conn: sqlite3.Connection, row: sqlite3.Row, data_dir: Path) -> dict:
    """What the card's apply-with-bot slot shows: application status/error, whether the bot
    can apply on this posting's ATS, and the most relevant screenshot if there is one."""
    a = apply.get(conn, row["id"])
    status = a["status"] if a else None
    shot = {"submitted": "post_submit.png", "needs_human": "needs_human.png", "failed": "failed.png"}.get(
        status or ""
    )
    if shot and not (data_dir / "receipts" / str(row["id"]) / shot).exists():
        shot = None
    rec = apply.answers(a)
    drafts = rec.get("drafts", [])
    return {
        "status": status,
        "drafts": drafts,
        "fields": rec.get("fields", []),
        "human": rec.get("human", []),
        "help": rec.get("help", []),
        "pending": status == "awaiting_final_confirm" and any(d["final"] != d["written"] for d in drafts),
        "error": a["error"] if a else None,
        "supported": apply.target(conn, row) is not None,
        "experimental": apply.experimental(conn, row),
        "shot": shot,
    }


def _bot_email_ctx(prof: Profile) -> dict:
    """Settings → Bot email values + what the Apply popover pre-fills. Never the password."""
    md = prof.dir / "profile.md"
    env = prof.env()
    return {
        "bot_email": forms.parse_profile(md.read_text()).get("email", "") if md.exists() else "",
        "imap_host": env.get("IMAP_HOST") or inbox.DEFAULT_HOST,
        "imap_user": env.get("IMAP_USER", ""),
        "imap_password_set": bool(env.get("IMAP_PASSWORD")),
    }


def _card_context(
    row: sqlite3.Row,
    state: reviews.PostingState,
    conn: sqlite3.Connection | None = None,
    salary_floor: int = 0,
    prof: Profile | None = None,
) -> dict:
    d = dict(row)
    d["fit_class"] = _fit_class(row["fit"])
    d["work_mode"] = WORK_MODE.get(_remote_label(row["location"], row["remote"]))
    d["age"] = _age(row["posted_at"])
    d["salary"] = _salary_chip(row, conn, salary_floor)
    d["salary_label"] = salary_label(row["salary_min"], row["salary_max"])
    d["reasons_list"] = top_n(row["reasons"])
    d["gaps_list"] = top_n(row["gaps"])
    d["state"] = state
    d["replies"] = (
        replies.suggestions(conn, row["id"], state.status) if conn is not None and state.applied else []
    )
    d["app"] = _apply_state(conn, row, prof.data_dir) if conn is not None and prof is not None else None
    d["record"] = records.get(conn, row["id"]) if conn is not None and state.applied else None
    return d


def _next_run_label(now: datetime | None = None) -> str:
    """Next scheduled run as "13:00" or "tomorrow 09:00" (launchd hours from jobbot.schedule)."""
    now = now or datetime.now()
    hours = schedule_hours()
    for h in hours:
        if h > now.hour:
            return f"{h:02d}:00"
    return f"tomorrow {hours[0]:02d}:00"


FILTER_LABELS = {"location": "location: {}", "near_home": "⭐ near home", "source": "source: {}",
                 "min_fit": "fit ≥ {}", "q": "“{}”", "pay_target": "pay ≥ target"}  # fmt: skip


def _filter_chips(filters: dict, base_url: str) -> list[tuple[str, str]]:
    """(label, url-with-this-filter-removed) for every active filter."""
    active = {k: v for k, v in filters.items() if v not in ("", None, False)}
    chips = []
    for k, v in active.items():
        if k not in FILTER_LABELS:  # e.g. sort: kept in every chip's URL, never a chip itself
            continue
        rest = {kk: vv for kk, vv in active.items() if kk != k}
        rest = {kk: (1 if vv is True else vv) for kk, vv in rest.items()}
        url = base_url + ("?" + urlencode(rest) if rest else "")
        chips.append((FILTER_LABELS[k].format(v), url))
    return chips


def _fit_buckets(fits: list[int]) -> list[tuple[str, int]]:
    """Same 10 buckets as score.fit_histogram, as (label, n) for the SVG chart."""
    buckets = [0] * 10
    for f in fits:
        buckets[min(f, 99) // 10] += 1
    return [(f"{i * 10}–{100 if i == 9 else i * 10 + 9}", n) for i, n in enumerate(buckets)]


# --- Search criteria form (criteria.yaml, edited from the Settings page) -------------------
# The template renders one flat dict whose keys are the form's field names, so the same
# template shows both a saved CriteriaConfig (_criteria_values) and, after a validation
# failure, the raw strings the browser just posted.

_NUM_DEFAULTS = {
    "seniority_min": 0, "seniority_max": 99, "salary_floor": 0, "max_age_days": 60, "exclude_contract": 12,
}  # fmt: skip


def _lines(text: str | None) -> list[str]:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


def _criteria_values(c: CriteriaConfig) -> dict:
    return {
        "salary_floor": c.salary_floor,
        "keep_if_salary_unknown": c.keep_if_salary_unknown,
        "max_age_days": c.max_age_days,
        "seniority_min": c.seniority.min,
        "seniority_max": c.seniority.max,
        "us_anywhere": c.location.us_anywhere,
        "remote": c.location.remote,
        "home_base": c.location.home_base,
        "metros": "\n".join(c.location.metros),
        "titles": "\n".join(c.titles),
        "queries": "\n".join(c.queries),
        "exclude_industries": "\n".join(c.exclude.industries),
        "exclude_companies": "\n".join(c.exclude.companies),
        "exclude_other": "\n".join(c.exclude.other),
        "exclude_contract": c.exclude.contract,
        "exclude_clearance": c.exclude.clearance,
        "exclude_no_sponsorship": c.exclude.no_sponsorship,
        "systems": "\n".join(f"{s.name}: {s.years:g}" for s in c.systems),
        "seed_soc_prefixes": "\n".join(c.seed_soc_prefixes),
    }


def _criteria_from_form(f, sources: dict[str, bool]) -> CriteriaConfig:
    """Form -> CriteriaConfig. Values go in as the strings the browser posted and pydantic does
    the coercing and the complaining (salary_floor "abc" -> ValidationError); an empty number
    box means "the default". `sources` is carried over untouched - the source toggles own it."""

    def num(k: str) -> object:
        return f.get(k) or _NUM_DEFAULTS[k]

    return CriteriaConfig.model_validate(
        {
            "functions": f.getlist("functions"),
            "titles": _lines(f.get("titles")),
            "seniority": {"min": num("seniority_min"), "max": num("seniority_max")},
            "location": {
                "us_anywhere": "us_anywhere" in f,
                "metros": _lines(f.get("metros")),
                "remote": f.get("remote"),
                "home_base": (f.get("home_base") or "").strip(),
            },
            "salary_floor": num("salary_floor"),
            "keep_if_salary_unknown": "keep_if_salary_unknown" in f,
            "max_age_days": num("max_age_days"),
            "exclude": {
                "industries": _lines(f.get("exclude_industries")),
                "companies": _lines(f.get("exclude_companies")),
                "contract": num("exclude_contract"),
                "clearance": "exclude_clearance" in f,
                "no_sponsorship": "exclude_no_sponsorship" in f,
                "other": _lines(f.get("exclude_other")),
            },
            # "SAP: 3" / "SAP" (no colon -> 0 years)
            "systems": [
                {"name": name.strip(), "years": years.strip() or 0}
                for name, _, years in (ln.partition(":") for ln in _lines(f.get("systems")))
            ],
            "queries": _lines(f.get("queries")),
            "sources": sources,
            "seed_soc_prefixes": _lines(f.get("seed_soc_prefixes")),
        }
    )


def _first_error(e: ValidationError) -> str:
    err = e.errors()[0]
    return f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"


def _function_groups(selected: list[str]) -> dict[str, list[str]]:
    """The checkbox groups: one per config/buckets/*.yaml, plus anything the file already lists
    that no bucket file defines (so a hand-edited key isn't silently dropped on the next save)."""
    groups = bucket_keys()
    known = {k for keys in groups.values() for k in keys}
    extra = [f for f in selected if f not in known]
    if extra:
        groups["not in config/buckets"] = extra
    return groups


def reload_app() -> FastAPI:
    """Factory for `jobbot serve --reload`: uvicorn re-imports this in a fresh worker on every code
    change, so it can't be handed a Settings object. --share travels as JOBBOT_SHARE=1."""
    settings = load_settings()
    if os.environ.get("JOBBOT_SHARE") == "1":
        settings = settings.model_copy(update={"share": True})
    return create_app(settings)


def create_app(settings: Settings, profiles_dir: Path = PROFILES_DIR) -> FastAPI:
    live = LiveSettings(settings)  # re-reads config/ + <vault>/Config on mtime change, per request
    csrf_token = token_hex(16)
    session_secret = token_hex(32)  # per-process: restarting `serve --share` logs everyone out
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.globals["dismiss_reasons"] = reviews.DISMISS_REASONS
    templates.env.globals["application_statuses"] = reviews.APPLICATION_STATUSES
    templates.env.globals["static_version"] = int((STATIC_DIR / "app.css").stat().st_mtime)
    app = FastAPI(title="jobbot")
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.state.csrf_token = csrf_token
    app.state.prompts = PromptStore(settings.vault_path)
    app.state.started_at = time.time()
    app.state.start_worker = start_worker  # tests swap this for a recorder

    def get_profile(name: str) -> Profile:
        d = profiles_dir / name
        if not d.is_dir():
            raise HTTPException(status_code=404, detail=f"profile '{name}' not found")
        return Profile(name=name, dir=d)

    def get_conn(prof: Profile = Depends(get_profile)):
        conn = db.connect(prof.db_path)
        db.migrate(conn)  # cheap no-op once a profile's db is current; keeps `serve` zero-setup
        try:
            yield conn
        finally:
            conn.close()

    def require_csrf(request: Request) -> None:
        if request.headers.get("x-csrf-token") != csrf_token:
            raise HTTPException(status_code=403, detail="missing or invalid CSRF token")

    def ctx(active: str, prof: Profile, **extra: object) -> dict:
        return {
            "active": active,
            "csrf_token": csrf_token,
            "profile_name": prof.name,
            "all_profiles": list_profiles(profiles_dir),
            "today": date.today().isoformat(),
            **_bot_email_ctx(prof),
            **extra,
        }

    @app.middleware("http")
    async def auth_gate(request: Request, call_next):
        settings = live.current()
        if (
            settings.share
            and settings.dashboard_password
            and request.url.path != "/login"
            and not request.url.path.startswith("/static/")
        ):
            cookie = request.cookies.get(auth.COOKIE_NAME)
            if not auth.verify_session_cookie(cookie, session_secret):
                if request.method == "GET":
                    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)
                # raising HTTPException here wouldn't be caught (this middleware runs outside
                # FastAPI's exception-handling layer), so return the 401 directly
                return Response(status_code=401, content="login required")
        return await call_next(request)

    @app.get("/login", response_class=HTMLResponse, include_in_schema=False)
    def login_form(request: Request, next: str = "/") -> HTMLResponse:
        return templates.TemplateResponse(request, "login.html", {"next": next, "error": None})

    @app.post("/login", include_in_schema=False)
    def login_submit(request: Request, password: str = Form(...), next: str = Form("/")) -> Response:
        settings = live.current()
        if not settings.dashboard_password or not auth.verify_password(password, settings.dashboard_password):
            return templates.TemplateResponse(
                request, "login.html", {"next": next, "error": "Wrong password"}, status_code=401
            )
        resp = RedirectResponse(next or "/", status_code=303)
        resp.set_cookie(
            auth.COOKIE_NAME,
            auth.make_session_cookie(session_secret),
            max_age=auth.SESSION_MAX_AGE,
            httponly=True,
            samesite="lax",
        )
        return resp

    # --- profile picker -----------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def home(request: Request) -> HTMLResponse:
        names = list_profiles(profiles_dir)
        week_ago = "-7 days"
        cards = []
        for name in names:
            prof = Profile(name=name, dir=profiles_dir / name)
            conn = db.connect(prof.db_path)
            db.migrate(conn)
            try:
                last_run = conn.execute("SELECT MAX(finished_at) FROM runs").fetchone()[0]
                new_n = conn.execute(
                    "SELECT COUNT(*) FROM postings WHERE status = 'queued' AND id NOT IN"
                    " (SELECT DISTINCT posting_id FROM reviews)"
                ).fetchone()[0]
                shortlisted_n = sum(1 for s in reviews.load_states(conn, name).values() if s.starred)
                applied_n = conn.execute(
                    "SELECT COUNT(DISTINCT posting_id) FROM reviews"
                    " WHERE action = 'applied' AND at >= datetime('now', ?)",
                    (week_ago,),
                ).fetchone()[0]
            finally:
                conn.close()
            cards.append(
                {
                    "name": name,
                    "last_run": last_run,
                    "new": new_n,
                    "shortlisted": shortlisted_n,
                    "applied_week": applied_n,
                }
            )
        return templates.TemplateResponse(
            request, "home.html", {"profiles": cards, "csrf_token": csrf_token, "error": None}
        )

    @app.post("/profiles", dependencies=[Depends(require_csrf)], include_in_schema=False)
    def new_profile(name: str = Form(...)) -> Response:
        """Dashboard twin of `jobbot profile init <name>`: copies the templates, then sends the
        browser to the new profile's Settings page (HX-Redirect) to fill in profile.md etc."""
        try:
            init_profile(name.strip(), live.current().vault_path, profiles_dir)
        except (ValueError, FileExistsError) as e:
            return HTMLResponse(f'<p class="error small">{e}</p>', status_code=400)
        return Response(headers={"HX-Redirect": f"/p/{name.strip()}/settings"})

    # --- per-profile pages ---------------------------------------------------------------

    @app.get("/p/{name}/", include_in_schema=False)
    def profile_root(name: str) -> RedirectResponse:
        return RedirectResponse(f"/p/{name}/queue")

    @app.get("/p/{name}/queue", response_class=HTMLResponse)
    def queue(
        request: Request,
        name: str,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
        location: str = "",
        near_home: bool = False,
        source: str = "",
        min_fit: str = "",  # str, not int: the form submits a blank field as "", which int would 422
        q: str = "",
        sort: str = "fit",
        pay_target: bool = False,
    ) -> HTMLResponse:
        min_fit = int(min_fit) if min_fit.strip().isdigit() else None
        sql, params = BASE_SQL + " WHERE p.status = 'queued'", []
        if location == "remote":
            sql += " AND p.remote = 1"
        elif location == "onsite":
            sql += " AND p.remote = 0"
        elif location == "hybrid":
            sql += " AND p.remote = 0 AND p.location LIKE '%hybrid%'"
        if near_home:
            sql += " AND p.near_home = 1"
        if source:
            sql += " AND p.source = ?"
            params.append(source)
        if min_fit is not None:
            sql += " AND s.fit >= ?"
            params.append(min_fit)
        if q:
            sql += " AND (p.title LIKE ? OR p.company LIKE ?)"
            params += [f"%{q}%", f"%{q}%"]
        sql += " ORDER BY s.fit DESC"
        rows = conn.execute(sql, params).fetchall()
        states = reviews.load_states(conn, name)
        crit = load_criteria_config(prof.criteria_path)
        floor = crit.salary_floor
        # "new + unreviewed": once a posting has any review action it belongs on a more
        # specific page (shortlist/dismissed/applied), not the triage queue.
        postings = [
            _card_context(r, states.get(r["id"], reviews.PostingState()), conn, floor, prof) for r in rows
        ]
        postings = [
            p for p in postings if not (p["state"].starred or p["state"].dismissed or p["state"].applied)
        ]
        # posted_at mixes ISO strings and Lever's epoch-ms, so sort on the parsed date, not in SQL
        if sort == "posted":
            postings.sort(key=lambda p: parse_posted_at(p["posted_at"]) or date.min, reverse=True)
        elif sort == "added":
            postings.sort(key=lambda p: p["first_seen"] or "", reverse=True)
        elif sort == "pay":  # pay first, fit breaks ties; unknown pay sinks to the bottom
            postings.sort(key=lambda p: (p["salary"]["pay"] or 0, p["fit"] or 0), reverse=True)
        if pay_target and crit.tc_floor:  # unknown pay is kept: hiding it would hide most postings
            postings = [p for p in postings if not p["salary"]["pay"] or p["salary"]["pay"] >= crit.tc_floor]
        sources = [
            r[0]
            for r in conn.execute("SELECT DISTINCT source FROM postings WHERE status='queued' ORDER BY 1")
        ]
        filters = {
            "location": location, "near_home": near_home, "source": source, "min_fit": min_fit, "q": q,
            "pay_target": pay_target, "sort": sort if sort in ("posted", "added", "pay") else "",
        }  # fmt: skip
        return templates.TemplateResponse(
            request, "queue.html",
            ctx(
                "queue", prof, postings=postings, sources=sources, filters=filters, tc_floor=crit.tc_floor,
                chips=_filter_chips(filters, f"/p/{name}/queue"), next_run=_next_run_label(),
            ),
        )  # fmt: skip

    @app.get("/p/{name}/shortlist", response_class=HTMLResponse)
    def shortlist(
        request: Request,
        name: str,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        states = reviews.load_states(conn, name)
        ids = [pid for pid, s in states.items() if s.starred and not s.dismissed]
        rows = _rows_for_ids(conn, ids)
        floor = load_criteria_config(prof.criteria_path).salary_floor
        postings = [_card_context(r, states[r["id"]], conn, floor, prof) for r in rows]
        postings.sort(key=lambda p: p["fit"] or 0, reverse=True)
        return templates.TemplateResponse(
            request, "shortlist.html", ctx("shortlist", prof, postings=postings)
        )

    @app.get("/p/{name}/applied", response_class=HTMLResponse)
    def applied(
        request: Request,
        name: str,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        states = reviews.load_states(conn, name)
        ids = [pid for pid, s in states.items() if s.applied]
        rows = _rows_for_ids(conn, ids)
        floor = load_criteria_config(prof.criteria_path).salary_floor
        postings = [_card_context(r, states[r["id"]], conn, floor, prof) for r in rows]
        postings.sort(key=lambda p: p["state"].applied_at or "", reverse=True)
        return templates.TemplateResponse(request, "applied.html", ctx("applied", prof, postings=postings))

    @app.get("/p/{name}/dismissed", response_class=HTMLResponse)
    def dismissed(
        request: Request,
        name: str,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        states = reviews.load_states(conn, name)
        ids = [pid for pid, s in states.items() if s.dismissed and not s.applied]
        rows = _rows_for_ids(conn, ids)
        postings = [_card_context(r, states[r["id"]]) for r in rows]  # no salary chip on this page
        return templates.TemplateResponse(
            request, "dismissed.html", ctx("dismissed", prof, postings=postings)
        )

    @app.get("/p/{name}/all", response_class=HTMLResponse)
    def all_postings(
        request: Request,
        name: str,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
        status: str = "",
        sort: str = "discovered",
        export: str = "",
    ) -> Response:
        sql, params = BASE_SQL, []
        if status:
            sql += " WHERE p.status = ?"
            params.append(status)
        sort_col = {
            "fit": "s.fit DESC", "company": "p.company ASC", "status": "p.status ASC",
        }.get(sort, "p.discovered_at DESC")  # fmt: skip
        sql += f" ORDER BY {sort_col}"
        rows = conn.execute(sql, params).fetchall()
        states = reviews.load_states(conn, name)

        if export == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["fit", "status", "company", "title", "location", "source", "reason", "review", "url"])
            for r in rows:
                s = states.get(r["id"])
                review = (
                    ("starred" if s and s.starred else "")
                    or ("dismissed" if s and s.dismissed else "")
                    or ("applied" if s and s.applied else "")
                )
                w.writerow(
                    [r["fit"], r["status"], r["company"], r["title"], r["location"], r["source"],
                     r["reason"], review, r["apply_url"] or r["url"] or ""]
                )  # fmt: skip
            return Response(content=buf.getvalue(), media_type="text/csv")

        postings = [
            dict(r)
            | {"state": states.get(r["id"], reviews.PostingState()), "fit_class": _fit_class(r["fit"])}
            for r in rows
        ]
        return templates.TemplateResponse(
            request, "all.html",
            ctx("all", prof, postings=postings, statuses=STATUSES, filters={"status": status, "sort": sort}),
        )  # fmt: skip

    @app.get("/p/{name}/job/{posting_id}", response_class=HTMLResponse)
    def job_detail(
        request: Request,
        name: str,
        posting_id: int,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        row = conn.execute(BASE_SQL + " WHERE p.id = ?", (posting_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404)
        state = reviews.state_for(conn, posting_id)
        history = conn.execute(
            "SELECT * FROM reviews WHERE posting_id = ? ORDER BY id DESC", (posting_id,)
        ).fetchall()
        floor = load_criteria_config(prof.criteria_path).salary_floor
        # HTMX (split view's right pane) gets just the detail fragment; a plain GET gets the page
        page = "_job_detail.html" if request.headers.get("hx-request") else "job.html"
        return templates.TemplateResponse(
            request, page, ctx("job", prof, p=_card_context(row, state, conn, floor, prof), history=history)
        )

    @app.get("/p/{name}/stats", response_class=HTMLResponse)
    def stats(
        request: Request,
        name: str,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        runs = conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 20").fetchall()
        fits = [
            r[0] for r in conn.execute(
                "SELECT s.fit FROM scores s WHERE s.rowid ="
                " (SELECT MAX(rowid) FROM scores s2 WHERE s2.posting_id = s.posting_id)"
            )
        ]  # fmt: skip
        states = reviews.load_states(conn, name)
        dismiss_counts: dict[str, int] = {}
        for s in states.values():
            if s.dismissed and s.dismiss_reason:
                dismiss_counts[s.dismiss_reason] = dismiss_counts.get(s.dismiss_reason, 0) + 1
        applied_status_counts: dict[str, int] = {}
        for s in states.values():
            if s.applied and s.status:
                applied_status_counts[s.status] = applied_status_counts.get(s.status, 0) + 1
        top_reason = max(dismiss_counts, key=dismiss_counts.get, default=None)
        hint_worthy = top_reason and dismiss_counts[top_reason] >= TUNE_HINT_MIN_COUNT
        tune_hint = TUNE_HINTS.get(top_reason) if hint_worthy else None
        top_companies = conn.execute(
            "SELECT company, COUNT(*) n FROM postings WHERE company IS NOT NULL"
            " GROUP BY company ORDER BY n DESC LIMIT 10"
        ).fetchall()
        return templates.TemplateResponse(
            request, "stats.html",
            ctx(
                "stats", prof,
                runs=runs,
                hist=_fit_buckets(fits),
                dismiss_counts=sorted(dismiss_counts.items(), key=lambda kv: -kv[1]),
                applied_status_counts=sorted(applied_status_counts.items(), key=lambda kv: -kv[1]),
                top_companies=[(r["company"], r["n"]) for r in top_companies],
                tune_hint=tune_hint,
                spend_today=db.spend_today(conn),
                spend_total=conn.execute("SELECT COALESCE(SUM(est_cost), 0) FROM model_usage").fetchone()[0],
            ),
        )  # fmt: skip

    @app.get("/p/{name}/usage", response_class=HTMLResponse)
    def usage(
        request: Request,
        name: str,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        runs = conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 50").fetchall()
        rows = conn.execute(
            "SELECT date, model, task, SUM(tokens_in) tin, SUM(tokens_out) tout, SUM(est_cost) cost,"
            " COUNT(*) n FROM model_usage GROUP BY date, model, task ORDER BY date DESC, cost DESC LIMIT 200"
        ).fetchall()
        return templates.TemplateResponse(
            request, "usage.html", ctx("usage", prof, runs=runs, usage=rows, spend_today=db.spend_today(conn))
        )

    def _sources_fragment(request: Request, name: str, prof: Profile) -> HTMLResponse:
        criteria = load_criteria_config(prof.criteria_path)
        return templates.TemplateResponse(
            request, "_sources.html",
            {
                "profile_name": name,
                "sources": effective_sources(settings, criteria),
                "overridden": set(criteria.sources),
                "browser_sources": BROWSER_SOURCES,
            },
        )  # fmt: skip

    def _criteria_fragment(
        request: Request,
        name: str,
        values: dict,
        functions: list[str],
        error: str | None = None,
        saved: bool = False,
        status_code: int = 200,
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            request, "_criteria.html",
            {
                "profile_name": name, "f": values, "functions": set(functions),
                "function_groups": _function_groups(functions), "error": error, "saved": saved,
            },
            status_code=status_code,
        )  # fmt: skip

    @app.post("/p/{name}/settings/criteria", dependencies=[Depends(require_csrf)])
    async def save_criteria(
        request: Request, name: str, prof: Profile = Depends(get_profile)
    ) -> HTMLResponse:
        """Every job-search preference, edited from the page instead of the YAML file. Always
        writes profiles/<name>/criteria.yaml, even when this profile was still reading the
        config/criteria.yaml fallback (`Profile.criteria_path`) - the shared default is never
        edited from a profile's page. Nothing caches criteria, so the next request and the
        next `jobbot run` both re-read the file."""
        form = await request.form()
        current = load_criteria_config(prof.criteria_path)
        try:
            cfg = _criteria_from_form(form, current.sources)  # source toggles own `sources:`
        except ValidationError as e:
            values = dict(form)
            return _criteria_fragment(
                request, name, values, form.getlist("functions"),
                error=_first_error(e), status_code=422,
            )  # fmt: skip
        save_criteria_config(cfg, prof.dir / "criteria.yaml")
        return _criteria_fragment(request, name, _criteria_values(cfg), cfg.functions, saved=True)

    @app.get("/p/{name}/settings", response_class=HTMLResponse)
    def settings_page(
        request: Request,
        name: str,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        settings = live.current()
        criteria = load_criteria_config(prof.criteria_path)
        prompts = app.state.prompts
        return templates.TemplateResponse(
            request, "settings.html",
            ctx(
                "settings", prof,
                score_threshold=settings.score_threshold,
                remote_filter=criteria.location.remote,
                vault_path=str(settings.vault_path),
                prompt_count=len(prompts.tasks()),
                prompt_tasks=prompts.tasks(),
                share=settings.share,
                sources=effective_sources(settings, criteria),
                overridden=set(criteria.sources),
                browser_sources=BROWSER_SOURCES,
                max_companies_per_run=settings.max_companies_per_run,
                config_files={n: str(config_path(n, settings.vault_path)) for n in VAULT_CONFIG_FILES},
                manual=_manual_companies(conn),
                just_added=None,
                f=_criteria_values(criteria),
                functions=set(criteria.functions),
                function_groups=_function_groups(criteria.functions),
                error=None,
                saved=False,
            ),
        )  # fmt: skip

    @app.post("/p/{name}/settings/sources/{source}/toggle", dependencies=[Depends(require_csrf)])
    def toggle_source(
        request: Request, name: str, source: str, prof: Profile = Depends(get_profile)
    ) -> HTMLResponse:
        """S8: flips the shared settings.yaml `sources:` flag (same thing `jobbot sources
        enable|disable` does) and refreshes the in-memory Settings so the page agrees."""
        if source not in DEFAULT_SOURCES:
            raise HTTPException(404, f"unknown source {source}")
        settings = live.current()
        current = effective_sources(settings, load_criteria_config(prof.criteria_path))[source]
        settings.sources = set_source_switch(
            source, not current, config_path("settings.yaml", settings.vault_path)
        )
        return _sources_fragment(request, name, prof)

    def _manual_companies(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT s.name, s.website, c.ats_type, c.ats_slug, c.last_fetched_at FROM company_seeds s"
            " LEFT JOIN companies c ON c.name = s.name WHERE s.hint_source = 'manual' ORDER BY s.name"
        ).fetchall()

    @app.post("/p/{name}/settings/companies", dependencies=[Depends(require_csrf)])
    def add_company(
        request: Request,
        name: str,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
        company: str = Form(...),
        website: str = Form(""),
    ) -> HTMLResponse:
        """ "Get me this company's jobs": same as `jobbot companies add` + `companies resolve`
        for that one name - append to config/companies_manual.yaml, seed it, find its ATS now
        (a handful of requests), so the next `jobbot run` fetches its postings first
        (never-fetched companies lead the round-robin)."""
        from jobbot.discover.pipeline import build_http_client

        company, website = company.strip(), website.strip() or None
        if not company:
            raise HTTPException(400, "company name required")
        manual = config_path("companies_manual.yaml", live.current().vault_path)
        companies.add_manual(conn, manual, company, website)
        with build_http_client(timeout=15.0) as http:
            res = companies.resolve(company, website, companies.Transport(http))
        companies.record(conn, company, res, "manual")
        return templates.TemplateResponse(
            request, "_companies.html",
            {"profile_name": name, "manual": _manual_companies(conn), "just_added": company},
        )  # fmt: skip

    @app.post("/p/{name}/settings/reload-prompts", dependencies=[Depends(require_csrf)])
    def reload_prompts() -> HTMLResponse:
        app.state.prompts.reload()
        return HTMLResponse(f"reloaded {len(app.state.prompts.tasks())} prompts")

    # --- actions (POST, CSRF-guarded, return the refreshed card fragment for HTMX) --------

    def _card_response(conn: sqlite3.Connection, name: str, posting_id: int) -> HTMLResponse:
        row = conn.execute(BASE_SQL + " WHERE p.id = ?", (posting_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404)
        state = reviews.state_for(conn, posting_id)
        prof = get_profile(name)
        floor = load_criteria_config(prof.criteria_path).salary_floor
        html = templates.get_template("_card.html").render(
            p=_card_context(row, state, conn, floor, prof), profile_name=name, csrf_token=csrf_token,
            today=date.today().isoformat(), **_bot_email_ctx(prof),
        )  # fmt: skip
        return HTMLResponse(html)

    # --- P3a apply with bot ---------------------------------------------------------------

    def _apply_slot(
        conn: sqlite3.Connection,
        prof: Profile,
        posting_id: int,
        error: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        row = conn.execute(BASE_SQL + " WHERE p.id = ?", (posting_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404)
        p = {"id": posting_id, "app": _apply_state(conn, row, prof.data_dir)}
        html = templates.get_template("_apply.html").render(
            p=p, profile_name=prof.name, apply_error=error, **_bot_email_ctx(prof)
        )
        return HTMLResponse(html, status_code=status_code)

    @app.get("/p/{name}/apply-status/{posting_id}", response_class=HTMLResponse)
    def apply_status(
        posting_id: int, prof: Profile = Depends(get_profile), conn: sqlite3.Connection = Depends(get_conn)
    ) -> HTMLResponse:
        return _apply_slot(conn, prof, posting_id)

    @app.get("/p/{name}/apply/attention")
    def apply_attention(name: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        """Read-only, polled by every dashboard page (app.js): the applications waiting on the
        human - needs_human, or Ready (awaiting_final_confirm) - with what the bot's tab points
        at. `key` changes whenever the state does, so a dismissed pop-up comes back only then."""
        rows = conn.execute(
            "SELECT a.posting_id, a.status, a.error, a.answers, p.company, p.title FROM applications a"
            " JOIN postings p ON p.id = a.posting_id"
            " WHERE a.status IN ('needs_human', 'awaiting_final_confirm') ORDER BY a.updated_at, a.posting_id"
        ).fetchall()
        out = []
        for r in rows:
            help_ = apply.answers(r).get("help", [])
            items = [f"{h['label']} — {h['why']}" if h.get("why") else h["label"] for h in help_]
            if not items and r["status"] == "needs_human" and r["error"]:
                items = [r["error"]]
            state = f"{r['posting_id']}|{r['status']}|{r['error']}|{items}"
            out.append({
                "id": r["posting_id"], "company": r["company"] or "", "title": r["title"] or "",
                "status": r["status"], "ready": r["status"] == "awaiting_final_confirm" and not items,
                "items": items, "note": r["error"] or "", "url": f"/p/{name}/job/{r['posting_id']}",
                "key": hashlib.sha1(state.encode()).hexdigest()[:16],
            })  # fmt: skip
        return {"items": out}

    @app.post("/p/{name}/postings/{posting_id}/apply", dependencies=[Depends(require_csrf)])
    def apply_start(
        posting_id: int,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
        email: str = Form(""),
    ) -> HTMLResponse:
        """The human's approval (hard rule 1): sets the application `approved` with the email
        typed in the popover, then makes sure this profile's worker is running."""
        email = email.strip()
        if not forms.EMAIL_RE.match(email):
            return _apply_slot(conn, prof, posting_id, f"“{email}” doesn't look like an email address", 422)
        row = conn.execute("SELECT * FROM postings WHERE id = ?", (posting_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404)
        if apply.form_url(conn, row) is None:
            return _apply_slot(conn, prof, posting_id, "the bot can't apply on this site yet", 422)
        if not apply.approve(conn, posting_id, email):
            return _apply_slot(conn, prof, posting_id, "already in progress or submitted", 409)
        app.state.start_worker(prof)
        return _apply_slot(conn, prof, posting_id)

    @app.post("/p/{name}/postings/{posting_id}/apply/confirm", dependencies=[Depends(require_csrf)])
    def apply_confirm(
        posting_id: int, prof: Profile = Depends(get_profile), conn: sqlite3.Connection = Depends(get_conn)
    ) -> HTMLResponse:
        ok = apply.confirm(conn, posting_id)
        return _apply_slot(conn, prof, posting_id, None if ok else "nothing waiting for confirmation")

    @app.post("/p/{name}/postings/{posting_id}/apply/answers", dependencies=[Depends(require_csrf)])
    async def apply_answers(
        request: Request,
        posting_id: int,
        prof: Profile = Depends(get_profile),
    ) -> HTMLResponse:
        """Save edits to the bot-drafted free-text answers; the waiting worker types them into
        the open form (the slot polls until it has, and Confirm stays disabled till then)."""
        form = await request.form()
        finals = {int(k[6:]): str(v) for k, v in form.items() if k.startswith("final_") and k[6:].isdigit()}
        conn = db.connect(prof.db_path)  # own connection: an async route runs on the loop thread
        try:
            ok = apply.edit_drafts(conn, posting_id, finals)
            return _apply_slot(
                conn, prof, posting_id, None if ok else "not waiting for confirmation any more"
            )
        finally:
            conn.close()

    @app.post("/p/{name}/postings/{posting_id}/apply/cancel", dependencies=[Depends(require_csrf)])
    def apply_cancel(
        posting_id: int, prof: Profile = Depends(get_profile), conn: sqlite3.Connection = Depends(get_conn)
    ) -> HTMLResponse:
        apply.cancel(conn, posting_id)
        return _apply_slot(conn, prof, posting_id)

    @app.get("/p/{name}/receipts/{posting_id}/{filename}")
    def receipt(posting_id: int, filename: str, prof: Profile = Depends(get_profile)) -> FileResponse:
        path = prof.data_dir / "receipts" / str(posting_id) / filename
        if filename not in RECEIPT_FILES or not path.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(path, media_type="image/png")

    @app.post("/p/{name}/settings/bot-email", dependencies=[Depends(require_csrf)])
    def save_bot_email(
        request: Request,
        prof: Profile = Depends(get_profile),
        email: str = Form(""),
        imap_host: str = Form(""),
        imap_user: str = Form(""),
        imap_password: str = Form(""),
    ) -> HTMLResponse:
        """Application email -> profile.md `Email:`; IMAP host/user/password -> the profile's
        .env (only those three keys touched; a blank password keeps the saved one)."""
        email, imap_user = email.strip(), imap_user.strip()
        bad = [v for v in (email, imap_user) if v and not forms.EMAIL_RE.match(v)]
        if bad:
            vals = _bot_email_ctx(prof) | {"bot_email": email, "imap_user": imap_user, "imap_host": imap_host}
            return templates.TemplateResponse(
                request, "_bot_email.html",
                {"profile_name": prof.name, **vals, "error": f"“{bad[0]}” isn't an email address"},
                status_code=422,
            )  # fmt: skip
        if email:
            forms.set_profile_email(prof.dir / "profile.md", email)
        updates = {"IMAP_HOST": "".join(imap_host.split()) or inbox.DEFAULT_HOST, "IMAP_USER": imap_user}
        if imap_password.strip():
            updates["IMAP_PASSWORD"] = "".join(
                imap_password.split()
            )  # Gmail shows app passwords in groups of 4
        set_env_keys(prof.dir / ".env", updates)
        return templates.TemplateResponse(
            request, "_bot_email.html", {"profile_name": prof.name, **_bot_email_ctx(prof), "saved": True}
        )

    @app.post("/p/{name}/settings/bot-email/test", dependencies=[Depends(require_csrf)])
    def test_bot_email(prof: Profile = Depends(get_profile)) -> HTMLResponse:
        err = inbox.test_login(prof.env())
        if err is None:
            return HTMLResponse('<span class="badge badge-success">connected ✓</span>')
        return HTMLResponse(f'<span class="error">{escape(err)}</span>')

    @app.post("/p/{name}/postings/{posting_id}/star", dependencies=[Depends(require_csrf)])
    def star(name: str, posting_id: int, conn: sqlite3.Connection = Depends(get_conn)) -> HTMLResponse:
        reviews.toggle_star(conn, posting_id, name)
        return _card_response(conn, name, posting_id)

    @app.post("/p/{name}/postings/{posting_id}/dismiss", dependencies=[Depends(require_csrf)])
    def dismiss_posting(
        name: str, posting_id: int, conn: sqlite3.Connection = Depends(get_conn), reason: str = Form("other")
    ) -> HTMLResponse:
        reviews.dismiss(conn, posting_id, name, reason)
        return _card_response(conn, name, posting_id)

    @app.post("/p/{name}/postings/{posting_id}/applied", dependencies=[Depends(require_csrf)])
    def mark_applied(
        name: str,
        posting_id: int,
        conn: sqlite3.Connection = Depends(get_conn),
        applied_date: str = Form(...),
        notes: str = Form(""),
        prof: Profile = Depends(get_profile),
    ) -> HTMLResponse:
        reviews.mark_applied(conn, posting_id, name, applied_date, notes)
        # applied by hand: assume the profile's current resume (fix with `jobbot record --replace`)
        records.record(conn, prof.data_dir, posting_id, resume=prof.dir / "resume.pdf", by="dashboard")
        return _card_response(conn, name, posting_id)

    @app.post("/p/{name}/postings/{posting_id}/status", dependencies=[Depends(require_csrf)])
    def set_status(
        name: str, posting_id: int, conn: sqlite3.Connection = Depends(get_conn), status: str = Form(...)
    ) -> HTMLResponse:
        reviews.set_status(conn, posting_id, name, status)
        return _card_response(conn, name, posting_id)

    @app.post("/p/{name}/postings/{posting_id}/note", dependencies=[Depends(require_csrf)])
    def add_note(
        name: str, posting_id: int, conn: sqlite3.Connection = Depends(get_conn), text: str = Form(...)
    ) -> HTMLResponse:
        reviews.add_note(conn, posting_id, name, text)
        return _card_response(conn, name, posting_id)

    @app.post("/p/{name}/replies/{reply_id}/{decision}", dependencies=[Depends(require_csrf)])
    def decide_reply(
        name: str,
        reply_id: int,
        decision: Literal["accept", "ignore"],
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        """P4: a reply suggestion's Apply (accept) / Ignore. Accept writes the status review row the
        dropdown would; nothing else ever changes a status from an email."""
        posting_id = replies.decide(conn, reply_id, name, decision == "accept")
        if posting_id is None:
            raise HTTPException(status_code=404)
        return _card_response(conn, name, posting_id)

    @app.post("/p/{name}/undo", dependencies=[Depends(require_csrf)])
    def undo(name: str, conn: sqlite3.Connection = Depends(get_conn)) -> HTMLResponse:
        row = reviews.undo_last(conn, name)
        if row is None:
            return HTMLResponse("nothing to undo")
        return HTMLResponse(f"undone: {row['action']} on posting #{row['posting_id']}")

    profile_page.register(
        app, templates=templates, get_profile=get_profile, get_conn=get_conn,
        require_csrf=require_csrf, ctx=ctx, live=live,
    )  # fmt: skip

    return app


def _rows_for_ids(conn: sqlite3.Connection, ids: list[int]) -> list[sqlite3.Row]:
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    return conn.execute(BASE_SQL + f" WHERE p.id IN ({placeholders})", ids).fetchall()
