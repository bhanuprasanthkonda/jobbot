"""jobbot CLI: discover / score / digest / run / serve / apply and the admin sub-commands."""

from __future__ import annotations

import fcntl
import functools
import json
import os
import time
from pathlib import Path
from typing import Annotated

import typer

from jobbot import companies as companies_
from jobbot import db
from jobbot.companies.cli import companies_app
from jobbot.config import (
    BROWSER_SOURCES,
    REPO,
    VAULT_CONFIG_FILES,
    Profile,
    Settings,
    config_path,
    effective_sources,
    init_profile,
    load_criteria_config,
    load_settings,
    load_sources_config,
    resolve_profile,
    save_sources_config,
    set_source_switch,
    vault_config_readme,
)
from jobbot.salary.cli import salary_app

app = typer.Typer(no_args_is_help=True, add_completion=False)
profile_app = typer.Typer(no_args_is_help=True)
sources_app = typer.Typer(no_args_is_help=True)
postings_app = typer.Typer(no_args_is_help=True)
browser_app = typer.Typer(no_args_is_help=True)
schedule_app = typer.Typer(no_args_is_help=True)
inbox_app = typer.Typer(no_args_is_help=True)
app.add_typer(profile_app, name="profile", help="Manage profiles/<name>/")
app.add_typer(sources_app, name="sources", help="Manage config/sources.yaml")
app.add_typer(postings_app, name="postings", help="Inspect discovered postings")
app.add_typer(browser_app, name="browser", help="LinkedIn/Indeed persistent browser profile")
app.add_typer(schedule_app, name="schedule", help="launchd schedule for `jobbot run`")
app.add_typer(inbox_app, name="inbox", help="Reply tracking: read the bot inbox, suggest status changes")
app.add_typer(salary_app, name="salary", help="Salary estimates (levels.fyi / H-1B LCA) for queued postings")
app.add_typer(companies_app, name="companies", help="S8 company universe: build seeds, resolve ATS, stats")

BROWSER_LOGIN_URLS = {
    "linkedin": "https://www.linkedin.com/login",
    "indeed": "https://www.indeed.com/account/login",
}
BROWSER_LOGIN_DOMAINS = {"linkedin": "linkedin.com", "indeed": "indeed.com"}

EXPECTED_LOCAL_MODEL = "Qwen3.6-35B-A3B-6bit"
PLAYWRIGHT_CACHE = Path.home() / "Library" / "Caches" / "ms-playwright"


class Ctx:
    settings: Settings
    profile: Profile


@app.callback()
def main(
    ctx: typer.Context,
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", envvar="JOBBOT_PROFILE", help="profiles/<name>")
    ] = None,
) -> None:
    ctx.obj = Ctx()
    ctx.obj.settings = load_settings()
    ctx.obj.profile_name = profile  # resolved lazily so `profile init` works before the dir exists


def _profile(ctx: typer.Context) -> Profile:
    return resolve_profile(ctx.obj.profile_name, ctx.obj.settings)


@app.command()
def migrate(ctx: typer.Context) -> None:
    """Apply pending SQL migrations to the profile's DB."""
    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    applied = db.migrate(conn)
    typer.echo(f"{prof.db_path}: applied {applied or 'nothing (up to date)'}")


@profile_app.command("init")
def profile_init(
    ctx: typer.Context,
    name: str,
    models: Annotated[
        str,
        typer.Option(
            "--models",
            help="local (oMLX/Ollama, $0) | cloud (API keys) | claude-code (your Claude login)",
        ),
    ] = "local",
) -> None:
    """Create profiles/<name>/ from the vault Templates and config/ defaults."""
    try:
        dest = init_profile(name, ctx.obj.settings.vault_path, models=models)
    except (ValueError, FileExistsError) as e:
        raise typer.BadParameter(str(e)) from e
    for f in sorted(p.name for p in dest.iterdir() if p.is_file()):
        typer.echo(f"  {f}")
    typer.echo(f"created {dest}. Fill in profile.md / screening_answers.md / base_resume.md and .env")


@app.command()
def discover(
    ctx: typer.Context,
    source: Annotated[
        str | None, typer.Option("--source", help="restrict to one adapter, e.g. greenhouse")
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="fetch + filter but don't write to the DB")
    ] = False,
) -> None:
    """Fetch every configured source, run the Tier-0 filter, dedupe, and store the result."""
    from jobbot.discover.pipeline import run_discovery

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    criteria = load_criteria_config(prof.criteria_path)
    stats = run_discovery(
        conn,
        criteria=criteria,
        sources_cfg=load_sources_config(),
        env=prof.env(),
        cache_dir=prof.data_dir / "cache",
        only_source=source,
        dry_run=dry_run,
        browser_data_dir=prof.data_dir,
        enabled=effective_sources(ctx.obj.settings, criteria),
        max_companies=ctx.obj.settings.max_companies_per_run,
    )
    typer.echo(
        f"fetched={stats.fetched} inserted={stats.inserted} updated={stats.updated} "
        f"filtered={stats.filtered} rejected={stats.rejected} dup_skipped={stats.skipped_duplicate} "
        f"salary_backfilled={stats.salary_backfilled}" + (" (dry-run: not saved)" if dry_run else "")
    )
    for e in stats.errors:
        typer.echo(f"  ! {e}")


@sources_app.command("probe")
def sources_probe(
    ctx: typer.Context,
    company: str,
    website: Annotated[
        str | None, typer.Option("--website", help="company site; enables the careers-page lookup")
    ] = None,
    pin: Annotated[
        bool, typer.Option("--pin", help="also pin the hit in config/sources.yaml `companies:`")
    ] = False,
) -> None:
    """Resolve one company to its ATS right now (S8 resolver: careers page, then slug probes
    on every supported ATS) and record it in the profile's `companies` table. `--pin` also
    writes it to sources.yaml as an override that every run fetches regardless of round-robin."""
    from jobbot.discover.pipeline import build_http_client

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    with build_http_client(timeout=15.0) as http:
        res = companies_.resolve(company, website, companies_.Transport(http))
    companies_.record(conn, company, res, "manual")
    if res.ats_type == "unknown":
        typer.echo(
            f"{company}: no ATS found (recorded as unknown, retried in {companies_.RETRY_UNKNOWN_DAYS} days)"
        )
        return
    typer.echo(f"{company}: {res.ats_type} slug={res.ats_slug} ({res.via})")
    if pin:
        sources_cfg = load_sources_config()
        if not any(c.name == company for c in sources_cfg.companies):
            from jobbot.discover.pipeline import company_cfg_from_row

            row = conn.execute(
                "SELECT name, ats_type, ats_slug FROM companies WHERE name = ?", (company,)
            ).fetchone()
            cfg = company_cfg_from_row(row)
            if cfg is not None:
                sources_cfg.companies.append(cfg)
                save_sources_config(sources_cfg)
                typer.echo(f"pinned in {config_path('sources.yaml')}")


config_app = typer.Typer(no_args_is_help=True)
app.add_typer(config_app, name="config", help="Where settings/sources/companies_manual are read from")


@config_app.command("show")
def config_show(ctx: typer.Context) -> None:
    """The live config files (all in <vault>/Config/; seeded from config/defaults/ on first use)."""
    vault = ctx.obj.settings.vault_path
    vault_config_readme(vault)
    for name in VAULT_CONFIG_FILES:
        typer.echo(f"{name:22} {config_path(name, vault)}")


def _set_switch(ctx: typer.Context, name: str, on: bool) -> None:
    try:
        sources = set_source_switch(name, on)
    except KeyError as e:
        raise typer.BadParameter(str(e)) from None
    typer.echo(f"{name}: {'on' if on else 'off'} (settings.yaml sources: "
               + ", ".join(f"{k}={'on' if v else 'off'}" for k, v in sources.items()) + ")")  # fmt: skip


@sources_app.command("enable")
def sources_enable(ctx: typer.Context, name: str) -> None:
    """Turn a discovery source on in config/settings.yaml (e.g. `linkedin`)."""
    _set_switch(ctx, name, True)


@sources_app.command("disable")
def sources_disable(ctx: typer.Context, name: str) -> None:
    """Turn a discovery source off in config/settings.yaml. Adapters stay; only the flag flips."""
    _set_switch(ctx, name, False)


@sources_app.command("status")
def sources_status(ctx: typer.Context) -> None:
    """Effective on/off per source for this profile (settings.yaml + criteria.yaml override),
    one `name on|off` line each - what search.command greps."""
    prof = _profile(ctx)
    for name, on in effective_sources(ctx.obj.settings, load_criteria_config(prof.criteria_path)).items():
        typer.echo(f"{name} {'on' if on else 'off'}")


@postings_app.command("list")
def postings_list(
    ctx: typer.Context,
    status: Annotated[str | None, typer.Option("--status")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 50,
    sort: Annotated[
        str | None, typer.Option("--sort", help="fit (score) or pay (total comp, then fit), highest first")
    ] = None,
    min_pay: Annotated[
        int | None, typer.Option("--min-pay", help="hide known pay below this (0 = criteria tc_floor)")
    ] = None,
    csv_out: Annotated[bool, typer.Option("--csv", help="CSV to stdout instead of the table")] = False,
) -> None:
    """Table of discovered postings. Default sort: most recently discovered first. Pay is the
    listed salary or the levels.fyi / H-1B estimate (`jobbot salary backfill`); unknown pay is
    never hidden by --min-pay."""
    from jobbot.salary import pay_for

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    query = (
        "SELECT p.id, p.company, p.title, p.location, p.remote, p.salary_min, p.salary_max,"
        " p.near_home, p.source, p.url, p.apply_url, p.status, p.reason, s.fit"
        " FROM postings p LEFT JOIN scores s ON s.posting_id = p.id"
        "   AND s.rowid = (SELECT MAX(rowid) FROM scores s2 WHERE s2.posting_id = p.id)"
    )
    params: list[object] = []
    if status:
        query += " WHERE p.status = ?"
        params.append(status)
    query += " ORDER BY " + ("s.fit DESC" if sort in ("fit", "pay") else "p.discovered_at DESC")
    if sort != "pay" and min_pay is None:  # pay is computed per row, so those slice after sorting
        query += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(query, params).fetchall()
    pay = {r["id"]: pay_for(conn, r) for r in rows}
    if min_pay is not None:
        floor = min_pay or load_criteria_config(prof.criteria_path).tc_floor
        rows = [r for r in rows if not pay[r["id"]] or pay[r["id"]] >= floor]
    if sort == "pay":
        rows.sort(key=lambda r: (pay[r["id"]] or 0, r["fit"] or 0), reverse=True)
    rows = rows[:limit]

    if csv_out:
        import csv
        import sys

        writer = csv.writer(sys.stdout)
        writer.writerow(
            ["id", "fit", "pay", "company", "title", "location", "remote", "salary_min", "salary_max",
             "near_home", "source", "status", "reason", "url"]
        )  # fmt: skip
        for r in rows:
            writer.writerow(
                [r["id"], r["fit"], pay[r["id"]], r["company"], r["title"], r["location"], r["remote"],
                 r["salary_min"], r["salary_max"], r["near_home"], r["source"], r["status"], r["reason"],
                 r["url"] or r["apply_url"] or ""]
            )  # fmt: skip
        return

    for r in rows:
        has_salary = r["salary_min"] or r["salary_max"]
        salary = f"${r['salary_min'] or '?'}-${r['salary_max'] or '?'}" if has_salary else "-"
        remote = "remote" if r["remote"] else ("onsite/hybrid" if r["remote"] is not None else "-")
        near = "*" if r["near_home"] else " "
        fit = f"{r['fit']:>3}" if r["fit"] is not None else "  -"
        tc = f"${pay[r['id']] // 1000}k" if pay[r["id"]] else "-"
        typer.echo(
            f"#{r['id']:<5} {fit} | {tc:>6} | {(r['company'] or '')[:24]:24} | "
            f"{(r['title'] or '')[:38]:38} | "
            f"{(r['location'] or '-')[:20]:20} | {remote:12} | {salary:15} | {near} | "
            f"{r['url'] or r['apply_url'] or ''}"
        )
    typer.echo(f"({len(rows)} rows)")


@postings_app.command("show")
def postings_show(ctx: typer.Context, posting_id: Annotated[int, typer.Argument()]) -> None:
    """One posting in full: title, company, URLs, pay, fit + reasons, description, record."""
    from jobbot import apply, records
    from jobbot.salary import estimate_for, pay_for

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    p = conn.execute("SELECT * FROM postings WHERE id = ?", (posting_id,)).fetchone()
    if p is None:
        raise typer.BadParameter(f"no posting {posting_id}")
    s = conn.execute(
        "SELECT fit, reasons, gaps FROM scores WHERE posting_id = ? ORDER BY rowid DESC LIMIT 1",
        (posting_id,),
    ).fetchone()
    est, pay = estimate_for(conn, posting_id), pay_for(conn, p)
    rec = records.get(conn, posting_id)
    typer.echo(f"#{p['id']} {p['title']} — {p['company']} ({p['location'] or '?'}) [{p['status']}]")
    typer.echo(f"posting: {p['url'] or '-'}\napply:   {p['apply_url'] or '-'}")
    typer.echo(f"bot can apply: {apply.form_url(conn, p) or 'no (apply by hand)'}")
    listed = (
        f"${p['salary_min'] or '?'}-${p['salary_max'] or '?'}" if p["salary_min"] or p["salary_max"] else "-"
    )
    typer.echo(
        f"pay: {f'${pay // 1000}k' if pay else 'unknown'} (listed {listed}"
        + (f"; {est.source} ${est.low // 1000}k-${est.high // 1000}k {est.kind})" if est else ")")
    )
    if s:
        typer.echo(f"fit: {s['fit']}  why: {s['reasons']}  gaps: {s['gaps']}")
    if rec:
        typer.echo(f"applied {rec['submitted_at']} with {rec['resume_version']} ({rec['resume_file']})")
    typer.echo(
        "\n"
        + (p["description"] or "(no description)")
        + ("\n\n" + p["requirements"] if p["requirements"] else "")
    )


@app.command()
def score(
    ctx: typer.Context,
    limit: Annotated[int | None, typer.Option("--limit", help="score at most N filtered postings")] = None,
    histogram: Annotated[
        bool, typer.Option("--histogram", help="print the fit distribution (buckets of 10) for this run")
    ] = False,
) -> None:
    """Extract requirements + fit-score every status=filtered posting via the router
    (extract_requirements, score — both local, thinking off). Fit >= score_threshold -> queued,
    else below_threshold; a schema failure that survives the router's retry -> score_failed.
    Also re-scores already-queued/below_threshold postings when the Scorer prompt version has
    moved on since they were last scored."""
    from jobbot.config import load_models_config
    from jobbot.models.prompts import PromptStore
    from jobbot.models.providers import build_providers
    from jobbot.models.router import Router
    from jobbot.resume import get_resume_summary
    from jobbot.score import fit_histogram, run_scoring

    prof = _profile(ctx)
    settings = ctx.obj.settings
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    models_cfg = load_models_config(prof.models_path)
    prompts = PromptStore(settings.vault_path)
    providers = build_providers(models_cfg, prof.env())
    router = Router(models_cfg, prompts, conn, providers, allow_opus=settings.allow_opus)
    criteria = load_criteria_config(prof.criteria_path)
    resume_summary = get_resume_summary(prof, router, settings.vault_path)
    stats = run_scoring(conn, router, resume_summary, criteria, settings.score_threshold, limit=limit)
    typer.echo(
        f"scored={stats.scored} queued={stats.queued} below_threshold={stats.below_threshold} "
        f"score_failed={stats.score_failed}"
    )
    if histogram:
        for line in fit_histogram(stats.fits):
            typer.echo(line)


@app.command()
def digest(ctx: typer.Context) -> None:
    """Write <vault>/Jobs/YYYY-MM-DD.md from the current DB state. No LLM call; idempotent -
    re-running the same day regenerates the same file."""
    from jobbot.digest import render_digest

    prof = _profile(ctx)
    settings = ctx.obj.settings
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    path = render_digest(
        conn,
        settings.vault_path,
        settings.score_threshold,
        prof.name,
        settings.digest_dir,
        dashboard_url=settings.dashboard_url_or_default(),
        salary_floor=load_criteria_config(prof.criteria_path).salary_floor,
    )
    typer.echo(str(path))


@app.command()
def run(
    ctx: typer.Context,
    histogram: Annotated[
        bool, typer.Option("--histogram", help="print the fit distribution (buckets of 10) for this run")
    ] = False,
    all_profiles: Annotated[
        bool, typer.Option("--all", help="run every profiles/<name>/ in sequence instead of just one")
    ] = False,
) -> None:
    """discover -> score -> digest, then a macOS notification. Never applies - applying is the
    separate dashboard-approved `jobbot apply --worker` (CLAUDE.md hard rule 1). `--all` loops this over
    every profile (S6: one Mac, multiple people); without it, runs the usual single
    `--profile`/`JOBBOT_PROFILE`/default_profile."""
    import uuid

    from jobbot.config import load_models_config
    from jobbot.digest import render_digest
    from jobbot.discover.pipeline import run_discovery
    from jobbot.logs import rotate
    from jobbot.models.prompts import PromptStore
    from jobbot.models.providers import build_providers
    from jobbot.models.router import Router
    from jobbot.resume import get_resume_summary
    from jobbot.salary import fill_estimates
    from jobbot.score import fit_histogram, run_scoring

    settings = ctx.obj.settings

    def _run_one(prof: Profile) -> None:
        # One run per profile at a time: a manual run overlapping the launchd one made both
        # score the same `filtered` backlog (seen live 2026-09-14). flock is released on exit,
        # crash included, so a stale lock can't wedge the schedule.
        prof.data_dir.mkdir(parents=True, exist_ok=True)
        lock = (prof.data_dir / "run.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            typer.echo(f"[{prof.name}] another `jobbot run` is in progress (data/run.lock held) - skipping")
            return
        try:
            _run_one_locked(prof)
        finally:
            lock.close()

    def _run_one_locked(prof: Profile) -> None:
        conn = db.connect(prof.db_path)
        db.migrate(conn)
        run_id = uuid.uuid4().hex[:10]

        logs_dir = REPO / "data" / "logs"  # where the launchd plist redirects stdout/stderr
        logs_dir.mkdir(parents=True, exist_ok=True)
        rotate(logs_dir / "jobbot.out.log")
        rotate(logs_dir / "jobbot.err.log")

        t0 = time.monotonic()
        criteria = load_criteria_config(prof.criteria_path)
        discover_stats = run_discovery(
            conn,
            criteria=criteria,
            sources_cfg=load_sources_config(),
            env=prof.env(),
            cache_dir=prof.data_dir / "cache",
            browser_data_dir=prof.data_dir,
            enabled=effective_sources(settings, criteria),
            max_companies=settings.max_companies_per_run,
        )
        discover_ms = int((time.monotonic() - t0) * 1000)

        t0 = time.monotonic()
        models_cfg = load_models_config(prof.models_path)
        prompts = PromptStore(settings.vault_path)
        providers = build_providers(models_cfg, prof.env())
        router = Router(models_cfg, prompts, conn, providers, allow_opus=settings.allow_opus)
        resume_summary = get_resume_summary(prof, router, settings.vault_path)
        score_stats = run_scoring(conn, router, resume_summary, criteria, settings.score_threshold)
        score_ms = int((time.monotonic() - t0) * 1000)

        # S7: Tier 0, rate-limited, every queued posting (cached per company+level)
        salary_stats = fill_estimates(conn)

        t0 = time.monotonic()
        digest_path = render_digest(
            conn,
            settings.vault_path,
            settings.score_threshold,
            prof.name,
            settings.digest_dir,
            run_id=run_id,
            dashboard_url=settings.dashboard_url_or_default(),
            salary_floor=criteria.salary_floor,
        )
        digest_ms = int((time.monotonic() - t0) * 1000)

        new_today = conn.execute(
            "SELECT COUNT(*) FROM postings WHERE status='queued' AND date(first_seen) = date('now')"
        ).fetchone()[0]
        queued_total = conn.execute("SELECT COUNT(*) FROM postings WHERE status='queued'").fetchone()[0]
        errors = discover_stats.errors
        conn.execute(
            "INSERT INTO runs (run_id, finished_at, discovered, filtered, rejected, scored, queued,"
            " below_threshold, new_today, discover_ms, score_ms, digest_ms, errors)"
            " VALUES (?, datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                discover_stats.fetched,
                discover_stats.filtered,
                discover_stats.rejected,
                score_stats.scored,
                queued_total,
                score_stats.below_threshold,
                new_today,
                discover_ms,
                score_ms,
                digest_ms,
                json.dumps(errors),
            ),
        )

        typer.echo(f"[{prof.name}] {new_today} new >= threshold")
        typer.echo(f"[{prof.name}] salary: found={salary_stats.found} looked_up={salary_stats.looked_up}")
        typer.echo(f"[{prof.name}] digest: {digest_path}")
        for e in errors:
            typer.echo(f"  ! {e}")
        if histogram:
            for line in fit_histogram(score_stats.fits):
                typer.echo(line)

        _inbox_stage(prof, conn, lambda: router)

        if settings.notify:
            from jobbot.notify import notify

            if not notify("jobbot", f"[{prof.name}] {new_today} new >= threshold"):
                typer.echo("  (notification failed)")

    if all_profiles:
        from jobbot.config import list_profiles

        names = list_profiles()
        if not names:
            typer.echo("no profiles found under profiles/")
        failed: list[str] = []
        for name in names:
            try:
                _run_one(resolve_profile(name, settings))
            except Exception as e:  # noqa: BLE001 - one broken profile must not stop the others
                typer.echo(f"[{name}] run failed: {e}")
                failed.append(name)
        if failed:
            raise typer.Exit(1)
    else:
        _run_one(_profile(ctx))


def _inbox_sync(prof: Profile, conn, router_factory, *, days=None, dry_run=False, quiet=False) -> None:
    """One reply-tracking pass (jobbot.replies.sync) and its log lines. `quiet` (the `jobbot run`
    stage): counts only, no per-message sender / subject lines in the launchd log."""
    from jobbot import replies

    res = replies.sync(
        conn, prof.name, prof.env(), functools.cache(router_factory), days=days, dry_run=dry_run
    )
    tag = f"[{prof.name}] inbox:"
    if res.skipped:
        typer.echo(f"{tag} skipped - {res.skipped}")
        return
    if not quiet:
        for m in res.matches:
            typer.echo(
                f"  {m.kind:<9} {m.source:<12} #{m.posting_id} {m.company} - {m.title}"
                f'  <-  {m.sender}  "{m.subject}"'
            )
    kinds = " ".join(f"{k}={n}" for k, n in sorted(res.by_kind.items()))
    typer.echo(
        f"{tag} {'(dry run) ' if dry_run else ''}scanned={res.scanned} new={len(res.matches)}"
        f"{f' ({kinds})' if kinds else ''} tier0={res.by_source['tier0']} model={res.by_source['model']}"
        f" known={res.known} dropped={res.dropped} unclassified={res.unclassified}"
    )
    if res.unclassified:
        typer.echo(f"{tag} {res.unclassified} not classified (is the model loaded?) - retried next sync")


def _inbox_stage(prof: Profile, conn, router_factory) -> None:
    """The last stage of `jobbot run` (after the digest): reply tracking. No IMAP credentials -> one
    log line; any IMAP / login error -> one log line. It never fails the run."""
    try:
        _inbox_sync(prof, conn, router_factory, quiet=True)
    except Exception as e:  # noqa: BLE001 - IMAP / login / anything
        typer.echo(f"[{prof.name}] inbox: failed - {type(e).__name__}: {str(e)[:200]}")


@inbox_app.command("sync")
def inbox_sync(
    ctx: typer.Context,
    days: Annotated[
        int | None, typer.Option("--days", min=1, help="read N days back instead of since the last sync")
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="print the matches; store nothing, leave the sync window alone")
    ] = False,
) -> None:
    """Read the bot inbox (read-only, nothing marked read) and store reply suggestions - rejected /
    interview / application received - for postings you applied to. Tier 0 phrase sets decide almost
    all of it; only an ambiguous mail goes to the classify_reply model task. It never changes a status:
    the Applied page shows each as a chip with Apply / Ignore. Prints sender, subject, posting, kind and
    source per match - never a message body."""
    from jobbot.apply.driver import build_router

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    try:
        _inbox_sync(
            prof, conn, lambda: build_router(prof, ctx.obj.settings, conn), days=days, dry_run=dry_run
        )
    except Exception as e:  # noqa: BLE001 - login / network: a message, not a traceback
        typer.echo(f"[{prof.name}] inbox: failed - {type(e).__name__}: {str(e)[:200]}")
        raise typer.Exit(1) from e


@app.command()
def serve(
    ctx: typer.Context,
    share: Annotated[
        bool, typer.Option("--share", help="bind 0.0.0.0 for Tailscale (needs settings.dashboard_password)")
    ] = False,
    reload: Annotated[bool, typer.Option("--reload", help="restart on code changes under jobbot/")] = False,
) -> None:
    """FastAPI + HTMX dashboard serving every profile from one process: `/` picks a profile,
    then /p/<name>/queue /shortlist /applied /dismissed /all /stats /usage /settings. Binds
    127.0.0.1 with no auth by default; --share (or settings.share) binds 0.0.0.0 behind a
    password gate (jobbot.web.auth) for Tailscale access from a phone."""
    import uvicorn

    from jobbot.config import list_profiles
    from jobbot.web.app import create_app

    settings = ctx.obj.settings
    if share:
        settings = settings.model_copy(update={"share": True})
    for name in list_profiles():
        db.migrate(db.connect(resolve_profile(name, settings).db_path))
    if settings.share and not settings.dashboard_password:
        typer.echo("refusing to bind 0.0.0.0: set settings.dashboard_password first (jobbot.web.auth)")
        raise typer.Exit(1)
    host = "0.0.0.0" if settings.share else "127.0.0.1"  # noqa: S104 - explicit opt-in via --share, password-gated
    if reload:
        # uvicorn needs an import string to reload; templates/static are re-read per request anyway
        os.environ["JOBBOT_SHARE"] = "1" if settings.share else ""
        pkg = str(Path(__file__).parent)
        uvicorn.run(
            "jobbot.web.app:reload_app",
            factory=True,
            reload=True,
            reload_dirs=[pkg],
            host=host,
            port=settings.port,
        )
    else:
        uvicorn.run(create_app(settings), host=host, port=settings.port)


@app.command()
def usage(ctx: typer.Context) -> None:
    """Token usage / estimated cost per day, per model and task, from model_usage."""
    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    rows = conn.execute(
        "SELECT date, model, task, SUM(tokens_in) tin, SUM(tokens_out) tout, SUM(est_cost) cost,"
        " COUNT(*) n FROM model_usage GROUP BY date, model, task ORDER BY date DESC, cost DESC"
    ).fetchall()
    for r in rows:
        typer.echo(
            f"{r['date']} | {r['model']:30} | {r['task']:22} | n={r['n']:>4} | "
            f"in={r['tin']:>7} out={r['tout']:>6} | ${r['cost']:.4f}"
        )
    typer.echo(f"today total: ${db.spend_today(conn):.4f}")


@app.command()
def doctor(ctx: typer.Context) -> None:
    """Check vault, oMLX (+ loaded model, + thinking toggle), keys, Playwright, DB."""
    from jobbot.config import load_models_config
    from jobbot.models.prompts import PROMPT_FILES, PromptStore
    from jobbot.models.providers.openai_compat import OpenAICompatProvider

    s = ctx.obj.settings
    ok_all = True

    def report(ok: bool | None, label: str, detail: str = "") -> None:
        nonlocal ok_all
        mark = {True: "OK  ", False: "FAIL", None: "--  "}[ok]
        if ok is False:
            ok_all = False
        typer.echo(f"[{mark}] {label}" + (f": {detail}" if detail else ""))

    # vault + prompts
    runtime = s.vault_path / "Prompts" / "Runtime"
    report(runtime.is_dir(), "vault path", str(s.vault_path))
    if runtime.is_dir():
        store = PromptStore(s.vault_path)
        missing = sorted(set(PROMPT_FILES) - set(store.tasks()))
        report(
            not missing,
            "runtime prompts",
            f"{len(store.tasks())} loaded" + (f", missing {missing}" if missing else ""),
        )

    # profile
    try:
        prof = _profile(ctx)
    except FileNotFoundError as e:
        report(False, "profile", str(e))
        raise typer.Exit(1) from None
    report(True, "profile", f"{prof.name} ({prof.dir})")
    env = prof.env()
    cfg = load_models_config(prof.models_path)
    report(True, "models.yaml", f"{prof.models_path.name} mode={cfg.mode}")

    # local endpoint(s)
    for pname, p in cfg.providers.items():
        if p.type != "openai_compat" or not p.local:
            continue
        key = env.get(p.api_key_env or "", "")
        prov = OpenAICompatProvider(base_url=p.base_url or "", api_key=key, local=True, timeout=600)
        try:
            available = prov.list_models()
        except Exception as e:  # noqa: BLE001 - doctor reports, never crashes
            report(False, f"{pname} reachable", f"{p.base_url} -> {type(e).__name__}: {str(e)[:120]}")
            continue
        report(True, f"{pname} reachable", p.base_url)
        loaded = prov.loaded_models()
        pinned = [m.model for m in cfg.models.values() if m.provider == pname]
        target = next((m for m in pinned if m != "auto"), None)
        if loaded is None:
            report(None, f"{pname} loaded model", f"no /models/status; available: {available}")
        else:
            report(
                EXPECTED_LOCAL_MODEL in loaded,
                f"{pname} loaded model",
                f"{loaded or 'nothing loaded'} (expect {EXPECTED_LOCAL_MODEL}"
                + (f"; will lazy-load {target} on first call" if not loaded and target else "")
                + ")",
            )
        # thinking toggle: send a tiny prompt both ways and compare
        try:
            model = target or prov.resolve_model("auto")
            q = dict(
                model=model,
                system="Answer with just the number.",
                user="What is 2+2?",
                max_tokens=300,
                json_schema=None,
                prompt_cache=False,
            )
            off = prov.complete(thinking=False, **q)
            on = prov.complete(thinking=True, **q)
            off_clean = off.reasoning is None and "<think>" not in off.text
            on_thinks = on.reasoning is not None
            report(
                off_clean,
                f"{pname} enable_thinking honoured",
                f"model={model} off: {off.tokens_out} tok, reasoning="
                f"{'none' if off.reasoning is None else 'PRESENT'}; on: {on.tokens_out} tok, "
                f"reasoning={'present' if on_thinks else 'none'}"
                + ("" if off_clean else " -> fall back to /no_think in prompts"),
            )
        except Exception as e:  # noqa: BLE001
            report(False, f"{pname} enable_thinking honoured", f"{type(e).__name__}: {str(e)[:160]}")

    # keys for the providers this mode can actually reach (never print values)
    import shutil

    used = {
        m.provider for m in cfg.models.values()
        if m.enabled and (cfg.mode != "local_only" or cfg.providers[m.provider].local)
    }  # fmt: skip
    for name in sorted(used):
        p = cfg.providers[name]
        if p.type == "claude_code":
            report(
                bool(shutil.which("claude")), f"{name}: claude CLI", shutil.which("claude") or "not on PATH"
            )
        elif p.api_key_env and not p.local:
            has_key = bool(env.get(p.api_key_env))
            report(has_key, p.api_key_env, "present" if has_key else f"absent - add it to {prof.dir}/.env")

    # playwright browsers
    browsers = sorted(d.name for d in PLAYWRIGHT_CACHE.glob("chromium*")) if PLAYWRIGHT_CACHE.is_dir() else []
    report(
        bool(browsers),
        "playwright browsers",
        ", ".join(browsers) or "none — run `uv run playwright install chromium`",
    )

    # browser profile (S4): saved LinkedIn/Indeed session cookies
    from jobbot.discover import browser as browser_mod

    browser_dir = prof.data_dir / "browser"
    sources_on = effective_sources(s, load_criteria_config(prof.criteria_path))
    for src_name in BROWSER_SOURCES:
        if not sources_on.get(src_name):
            report(None, f"browser: {src_name}", "disabled (settings.yaml sources) - no login needed")
            continue
        logged_in = browser_mod.check_login(browser_dir, BROWSER_LOGIN_DOMAINS[src_name])
        report(
            logged_in,
            f"browser: {src_name} logged in",
            "cookies present" if logged_in else f"run `jobbot browser login --source {src_name}`",
        )

    # S8 company universe
    n_companies = conn_companies = None
    try:
        conn_companies = db.connect(prof.db_path)
        if not db.pending_migrations(conn_companies):
            st = companies_.stats(conn_companies)
            n_companies = st["resolved"]
            report(
                n_companies > 0,
                "companies resolved",
                f"{n_companies} with a known ATS, {st['unknown']} unknown, "
                f"{st['unresolved_seeds']} seeds pending"
                + ("" if n_companies else " - run `jobbot companies build` then `jobbot companies resolve`"),
            )
    finally:
        if conn_companies is not None:
            conn_companies.close()

    # launchd schedule (S4)
    from jobbot import schedule as schedule_mod

    sched = schedule_mod.status()
    sched_ok = sched == "loaded"
    # optional (macOS only): not having it is not a failure
    report(
        True if sched_ok else None,
        "launchd schedule",
        sched if sched_ok else f"{sched} (optional) — `jobbot schedule install` to run every few hours",
    )

    # db
    conn = db.connect(prof.db_path)
    pending = [f.name for f in db.pending_migrations(conn)]
    report(
        not pending,
        "db migrated",
        f"{prof.db_path}" + (f" pending {pending} — run `jobbot migrate`" if pending else ""),
    )

    raise typer.Exit(0 if ok_all else 1)


@app.command("apply")
def apply_cmd(
    ctx: typer.Context,
    posting_id: Annotated[
        int | None, typer.Argument(help="posting id (from the dashboard / postings list)")
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="fill the form, screenshot, never submit")
    ] = False,
    worker: Annotated[
        bool, typer.Option("--worker", help="process approved postings (dashboard starts this)")
    ] = False,
    confirm: Annotated[
        bool, typer.Option("--confirm", help="confirm submit of an awaiting_final_confirm posting")
    ] = False,
    cancel: Annotated[
        bool, typer.Option("--cancel", help="cancel a queued / filling / awaiting posting")
    ] = False,
    email: Annotated[
        str | None, typer.Option("--email", help="--dry-run: email to type (default profile.md)")
    ] = None,
) -> None:
    """P3a apply-with-bot (Greenhouse / Lever / Ashby). Approval only comes from the dashboard's
    "Apply with bot" click (hard rule 1); this command fills (--dry-run), runs the worker, or
    confirms/cancels one the dashboard approved."""
    from jobbot import apply
    from jobbot.apply import driver

    prof = _profile(ctx)
    settings = ctx.obj.settings
    if worker:
        # loop: an approval that lands while the previous worker was exiting is still picked up
        while True:
            n = driver.run_worker(prof, settings)
            conn = db.connect(prof.db_path)
            pending = conn.execute("SELECT 1 FROM applications WHERE status = 'approved'").fetchone()
            conn.close()
            if not (n and pending and n < settings.max_applications_per_run):
                break
        return
    if posting_id is None:
        raise typer.BadParameter("give a posting id, or --worker")
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    if confirm or cancel:
        ok = apply.confirm(conn, posting_id) if confirm else apply.cancel(conn, posting_id)
        row = apply.get(conn, posting_id)
        typer.echo(
            f"{posting_id}: {row['status'] if row else 'no application'}" + ("" if ok else " (unchanged)")
        )
        raise typer.Exit(0 if ok else 1)
    if not dry_run:
        raise typer.BadParameter(
            "approve from the dashboard (Apply with bot); here only --dry-run/--confirm/--cancel"
        )
    _apply_dry_run(prof, settings, conn, posting_id, email)


@app.command("record")
def record_cmd(
    ctx: typer.Context,
    posting_id: Annotated[int, typer.Argument(help="posting id")],
    resume: Annotated[
        Path | None, typer.Option("--resume", help="the exact file sent (default profile resume.pdf)")
    ] = None,
    version: Annotated[str | None, typer.Option("--version", help="label, e.g. 2026-12-01_python")] = None,
    cover_letter: Annotated[
        Path | None, typer.Option("--cover-letter", help="text file of the letter sent")
    ] = None,
    replace: Annotated[bool, typer.Option("--replace", help="overwrite an existing record")] = False,
) -> None:
    """Write the strict application record for a posting you applied to (JD snapshot, URL,
    resume file + version, cover letter). Also marks it applied. Never submits anything."""
    from datetime import date

    from jobbot import records, reviews

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    resume = resume or prof.dir / "resume.pdf"
    if not resume.exists():
        raise typer.BadParameter(f"no resume at {resume}")
    letter = cover_letter.read_text() if cover_letter else None
    if not records.record(
        conn, prof.data_dir, posting_id, resume=resume, version=version, cover_letter=letter,
        by="cli", replace=replace,
    ):  # fmt: skip
        typer.echo(f"{posting_id}: no such posting, or already recorded (use --replace)")
        raise typer.Exit(1)
    if not reviews.state_for(conn, posting_id).applied:
        reviews.mark_applied(conn, posting_id, prof.name, date.today().isoformat(), "recorded via CLI")
    conn.commit()
    r = records.get(conn, posting_id)
    typer.echo(f"{posting_id}: recorded {r['resume_version']} -> {r['resume_file']}")


@app.command("draft-email")
def draft_email(
    ctx: typer.Context,
    posting_id: Annotated[int, typer.Argument(help="posting id")],
    to: Annotated[str, typer.Option("--to", help="recruiter's email address")],
    name: Annotated[str, typer.Option("--name", help="recruiter's name (first word is used)")] = "",
) -> None:
    """Write a recruiter email DRAFT (.eml, resume attached) for a posting. Never sends: open
    the file in your mail app, check it, send it yourself. Off unless settings recruiter_drafts."""
    from jobbot import outreach

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    try:
        path = outreach.write_draft(
            conn, prof, posting_id, to, name, enabled=ctx.obj.settings.recruiter_drafts
        )
    except (outreach.DraftsDisabled, KeyError) as e:
        typer.echo(str(e))
        raise typer.Exit(1) from None
    typer.echo(f"draft (not sent): {path}")


def _apply_dry_run(prof: Profile, settings: Settings, conn, posting_id: int, email: str | None) -> None:
    import sys

    from playwright.sync_api import sync_playwright

    from jobbot.apply import Stop, driver, forms

    row = driver.posting_row(conn, posting_id)
    if row is None:
        raise typer.BadParameter(f"no posting {posting_id}")
    profile_md = (prof.dir / "profile.md").read_text() if (prof.dir / "profile.md").exists() else ""
    email = email or forms.parse_profile(profile_md).get("email", "")
    c = driver.Ctx(prof, settings, conn, driver.build_router(prof, settings, conn), row, email)
    held = driver.lock(prof)
    if held is None:
        typer.echo("the apply worker is running (it owns the browser profile) - try again when it's done")
        raise typer.Exit(1)
    try:
        driver.preflight(c)
        with sync_playwright() as pw:
            bctx = driver.launch(pw, prof)
            page = bctx.new_page()
            try:
                shot = driver.fill_form(page, c, shot="dry_run.png")
                typer.echo(f"filled, NOT submitted (dry run). screenshot: {shot}")
            except Stop as s:
                driver._shot(page, c, "dry_run.png")
                typer.echo(f"{s.status}: {s.reason} (screenshot: {c.receipts / 'dry_run.png'})")
            for r in c.fields:  # what's in the form now and who put it there
                typer.echo(
                    f"{'!' if r['flag'] else ' '} {r['label'][:60]}: {r['value'][:60]!r} [{r['source']}]"
                )
            if sys.stdin.isatty():
                typer.echo("press Enter to close the browser")
                input()
            bctx.close()
    except Stop as s:
        typer.echo(f"{s.status}: {s.reason}")
    finally:
        held.close()


@browser_app.command("login")
def browser_login(
    ctx: typer.Context,
    source: Annotated[str, typer.Option("--source", help="linkedin or indeed")] = "linkedin",
) -> None:
    """Opens a real, visible browser window on the persistent profile
    (profiles/<name>/data/browser/) so you can log in yourself. The bot never enters
    credentials (CLAUDE.md hard rule 3) — it only ever reads the session cookies this leaves
    behind, read-only, to view search results. Log in, then press Enter here. Exits non-zero
    (for search.command's login-stamp gate) unless a cookie for the domain actually shows up."""
    if source not in BROWSER_LOGIN_URLS:
        raise typer.BadParameter("source must be linkedin or indeed")
    from playwright.sync_api import sync_playwright

    from jobbot.discover.browser import cookies_for_domain

    prof = _profile(ctx)
    browser_dir = prof.data_dir / "browser"
    browser_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(str(browser_dir), headless=False)
        page = context.new_page()
        page.goto(BROWSER_LOGIN_URLS[source])
        typer.echo(f"log into {source} in the opened window, then press Enter here when done")
        input()
        logged_in = bool(cookies_for_domain(context, BROWSER_LOGIN_DOMAINS[source]))
        context.close()
    if not logged_in:
        typer.echo(f"no {BROWSER_LOGIN_DOMAINS[source]} cookies found — login likely didn't complete")
        raise typer.Exit(1)
    typer.echo(f"session saved to {browser_dir}")


@schedule_app.command("install")
def schedule_install(ctx: typer.Context) -> None:
    """Installs (or replaces) the launchd agent ~/Library/LaunchAgents/com.jobbot.agent.plist,
    running `jobbot run --all` (every profile, one after another) at 09:00, 13:00 and 16:00.
    Logs to data/logs/ (rotated by `jobbot run` itself, launchd has no rotation)."""
    from jobbot import schedule

    path = schedule.install(REPO, REPO / "data" / "logs")
    typer.echo(f"installed {path} (hours: {schedule.schedule_hours()})")


@schedule_app.command("uninstall")
def schedule_uninstall(ctx: typer.Context) -> None:
    """Unloads and removes the launchd agent."""
    from jobbot import schedule

    typer.echo("uninstalled" if schedule.uninstall() else "not installed")


@schedule_app.command("status")
def schedule_status(ctx: typer.Context) -> None:
    """Whether the launchd agent is installed and loaded."""
    from jobbot import schedule

    typer.echo(schedule.status())


if __name__ == "__main__":
    app()
