"""`jobbot companies ...` sub-app (S8). Same shape as jobbot/salary/cli.py: no import of
jobbot.cli (circular), `_profile()` is the same one-liner."""

from __future__ import annotations

import time
from typing import Annotated

import typer

from jobbot import companies, db
from jobbot.companies import seeds
from jobbot.config import Profile, config_path, load_criteria_config, load_sources_config, resolve_profile

companies_app = typer.Typer(no_args_is_help=True)


def _profile(ctx: typer.Context) -> Profile:
    return resolve_profile(ctx.obj.profile_name, ctx.obj.settings)


def _conn(ctx: typer.Context):
    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    return prof, conn


@companies_app.command("build")
def companies_build(
    ctx: typer.Context,
    source: Annotated[
        str | None, typer.Option("--source", help="only one seed source: h1b|yc|levelsfyi|manual|postings")
    ] = None,
) -> None:
    """Fill `company_seeds` from every seed source: H-1B LCA filers (needs `jobbot salary
    update-lca` first), levels.fyi popular companies, the YC directory (US, active, hiring or
    10+ people), config/companies_manual.yaml, and companies behind our own Adzuna/JSearch
    hits. Network sources are one GET each, cached 90 days; re-running is cheap."""
    from jobbot.discover.pipeline import build_http_client

    prof, conn = _conn(ctx)
    cache_dir = prof.data_dir / "cache"
    want = lambda s: source in (None, s)  # noqa: E731
    with build_http_client(timeout=60.0) as http:
        conn.execute("BEGIN")
        if want("manual"):
            typer.echo(f"manual: {seeds.from_manual(conn, config_path('companies_manual.yaml'))}")
        if want("postings"):
            typer.echo(f"postings: {seeds.from_postings(conn)}")
        if want("yc"):
            typer.echo(f"yc: {seeds.from_yc(conn, cache_dir, http)}")
        if want("levelsfyi"):
            typer.echo(f"levelsfyi: {seeds.from_levelsfyi(conn, cache_dir, http)}")
        if want("h1b"):
            xlsx = cache_dir / "lca_latest.xlsx"
            if xlsx.exists():
                typer.echo("h1b: reading LCA file (a few minutes) ...")
                soc_prefixes = load_criteria_config(prof.criteria_path).seed_soc_prefixes
                typer.echo(
                    f"h1b: {seeds.from_h1b(conn, xlsx, soc_prefixes)} employers"
                    f" with >= {seeds.MIN_H1B_FILINGS} filings"
                )
            else:
                typer.echo(f"h1b: skipped - {xlsx} missing, run `jobbot salary update-lca` first")
        conn.execute("COMMIT")
    typer.echo(f"seeds: {companies.stats(conn)['distinct_seeds']} distinct companies")


@companies_app.command("resolve")
def companies_resolve(
    ctx: typer.Context,
    limit: Annotated[int | None, typer.Option("--limit", help="stop after N companies")] = None,
    source: Annotated[str | None, typer.Option("--source", help="only seeds from this source")] = None,
) -> None:
    """Resolve pending seeds to an ATS (careers page, then Greenhouse/Lever/Ashby/
    SmartRecruiters/Workable/BambooHR slug probes) at <= 2 requests/s. Misses are recorded as
    `unknown` and retried after 30 days. Progress is one line per company, so this is safe
    to run in the background and tail."""
    from jobbot.discover.pipeline import build_http_client

    _, conn = _conn(ctx)
    blocklist = load_sources_config().blocklist
    pending = companies.pending_seeds(conn, limit=limit, source=source, blocklist=blocklist)
    typer.echo(f"resolving {len(pending)} companies ...")
    hits = 0
    t0 = time.monotonic()
    with build_http_client(timeout=15.0) as http:
        transport = companies.Transport(http)
        for i, seed in enumerate(pending, 1):
            res = companies.resolve(seed["name"], seed["website"], transport)
            companies.record(conn, seed["name"], res, seed["hint_source"])
            hits += res.ats_type != "unknown"
            typer.echo(
                f"[{i}/{len(pending)}] {seed['name']}: {res.ats_type}"
                + (f" {res.ats_slug} ({res.via})" if res.ats_slug else "")
            )
    typer.echo(
        f"done: {hits}/{len(pending)} resolved, {transport.requests} requests"
        f" in {int(time.monotonic() - t0)}s"
    )


@companies_app.command("stats")
def companies_stats(ctx: typer.Context) -> None:
    """Seeds by source, resolved by ATS type, unresolved, last resolved."""
    _, conn = _conn(ctx)
    s = companies.stats(conn)
    typer.echo(
        "seeds by source: "
        + ", ".join(f"{k}={v}" for k, v in s["seeds_by_source"].items())
        + f" (distinct {s['distinct_seeds']})"
    )
    typer.echo(
        "resolved by ATS: "
        + (", ".join(f"{k}={v}" for k, v in s["resolved_by_ats"].items()) or "none")
        + f" (total {s['resolved']})"
    )
    typer.echo(f"unknown (probed, no ATS found): {s['unknown']}")
    typer.echo(f"unresolved seeds (not probed yet): {s['unresolved_seeds']}")
    typer.echo(f"last resolved: {s['last_resolved'] or 'never'}")


@companies_app.command("add")
def companies_add(
    ctx: typer.Context,
    name: str,
    website: Annotated[
        str | None, typer.Option("--website", help="company site, e.g. https://acme.com")
    ] = None,
) -> None:
    """Append a company to config/companies_manual.yaml and seed it (source=manual, top
    priority). Then `jobbot companies resolve` finds its ATS."""
    _, conn = _conn(ctx)
    companies.add_manual(conn, config_path("companies_manual.yaml"), name, website)
    typer.echo(f"added {name}" + (f" ({website})" if website else "") + " - run `jobbot companies resolve`")
