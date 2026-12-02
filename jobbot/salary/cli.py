"""`jobbot salary ...` sub-app. Not wired into jobbot/cli.py during this phase (file
ownership - see HANDOFF.md for the exact `app.add_typer(...)` line to paste in). Deliberately
does not import jobbot.cli (that would be a circular import once this is wired in), so
`_profile()` is a small local copy of the same one-liner cli.py's own commands use."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from jobbot import db
from jobbot.config import Profile, resolve_profile

salary_app = typer.Typer(no_args_is_help=True)


def _profile(ctx: typer.Context) -> Profile:
    return resolve_profile(ctx.obj.profile_name, ctx.obj.settings)


@salary_app.command("lookup")
def salary_lookup(
    ctx: typer.Context,
    company: str,
    title: str,
    seniority: Annotated[str, typer.Option("--seniority", help="ic | senior_ic | manager | ...")] = "ic",
) -> None:
    """Manual one-off check against levels.fyi then the H-1B LCA table. Doesn't touch the
    cache table - for spot-checking a company/title, not for the digest pipeline."""
    from jobbot.salary import h1b, levelsfyi

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    for provider in (levelsfyi.LevelsFyiProvider(), h1b.H1BLcaProvider(conn)):
        result = provider.lookup(company=company, title=title, seniority=seniority, location=None)
        if result is not None:
            suffix = " TC" if result.kind == "total" else ""
            line = (
                f"{result.source}: ${result.low:,}-${result.high:,}{suffix} {result.url or result.note or ''}"
            )
            typer.echo(line.strip())
            return
    typer.echo("no estimate found")


@salary_app.command("backfill")
def salary_backfill(
    ctx: typer.Context,
    limit: Annotated[int | None, typer.Option("--limit", help="stop after N live lookups")] = None,
    retry_misses: Annotated[
        str | None,
        typer.Option(
            "--retry-misses",
            help="'h1b': re-run only the H-1B matcher over the cached H-1B-sourced estimates"
            " (after a matcher or LCA-data change). No network, ignores the 30-day window.",
        ),
    ] = None,
) -> None:
    """Fills salary_estimates for every queued posting, listed salary or not (levels.fyi, then
    the H-1B LCA fallback). Rate-limited to <=1 levels.fyi request/5s; each (company, level)
    is cached 30 days, so a repeat run mostly just reports cache hits."""
    from jobbot.salary import fill_estimates, retry_h1b

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    if retry_misses is not None:
        if retry_misses != "h1b":
            raise typer.BadParameter("only 'h1b' is supported", param_hint="--retry-misses")
        stats = retry_h1b(conn)
        typer.echo(f"h1b retried={stats.looked_up} now_found={stats.found}")
        return
    stats = fill_estimates(conn, limit=limit)
    typer.echo(
        f"looked_up={stats.looked_up} found={stats.found} cached_hit={stats.cached_hit} "
        f"skipped_recent_miss={stats.skipped_recent_miss} skipped_no_family={stats.skipped_no_family}"
    )


@salary_app.command("stats")
def salary_stats(ctx: typer.Context) -> None:
    """Coverage of queued postings: % with a listed salary, % with only an estimate, % unknown,
    plus how many have a levels.fyi range (listed salary or not)."""
    from jobbot.salary import coverage

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    c = coverage(conn)
    typer.echo(
        f"queued={c.total} listed={c.listed} ({c.listed_pct:.0f}%) "
        f"estimated={c.estimated} ({c.estimated_pct:.0f}%) unknown={c.unknown} ({c.unknown_pct:.0f}%) "
        f"levels_range={c.levels_range}"
    )


@salary_app.command("update-lca")
def salary_update_lca(
    ctx: typer.Context,
    url: Annotated[
        list[str] | None,
        typer.Option("--url", help="DOL LCA disclosure xlsx URL; repeat for several, newest first"),
    ] = None,
    file: Annotated[
        list[Path] | None,
        typer.Option("--file", help="an already-downloaded disclosure xlsx; repeat for several"),
    ] = None,
) -> None:
    """Rebuilds the H-1B fallback table from the given DOL LCA disclosure files: the median base
    pay over every filing per (employer, title), for the SOC codes this bot's roles fall under.
    Each --url is streamed to profiles/<name>/data/cache/ (hundreds of MB; the first, i.e.
    newest, one as lca_latest.xlsx, which `companies build` reads). The DOL files are
    cumulative within a fiscal year, so pass one per fiscal year (its latest quarter) - cases
    seen twice are counted once. The table always equals exactly the files passed."""
    from jobbot.salary import h1b

    prof = _profile(ctx)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    cache = prof.data_dir / "cache"
    paths: list[Path] = []
    for i, u in enumerate(url or ([] if file else [h1b.DEFAULT_LCA_URL])):
        dest = cache / ("lca_latest.xlsx" if i == 0 else f"lca_{u.rsplit('/', 1)[-1]}")
        typer.echo(f"downloading {u} -> {dest} ...")
        paths.append(h1b.download(u, dest))
    paths += file or []
    n = h1b.parse_and_store(conn, paths)
    typer.echo(f"stored {n} (employer, title) medians from {len(paths)} file(s)")
