---
name: search
description: Run jobbot discovery and show a ranked shortlist, highest pay first, then best fit. Use when the user types /search or asks to find, refresh or rank jobs with jobbot.
---

# /search: find jobs, rank by pay then fit

Drives the `jobbot` CLI in this repo. Follow [docs/RULES.md](../../../docs/RULES.md).
It fetches public job feeds and scores postings. It never applies and never sends anything.

**Reads:** `profiles/<name>/criteria.yaml`, `base_resume.md` (via the cached resume summary),
`models.yaml`, `.env` (keys, never printed), public ATS feeds / aggregator APIs.
**Writes:** `profiles/<name>/data/jobbot.db` (postings, scores, salary cache, runs) and the
digest note `vault/Jobs/<name>/YYYY-MM-DD.md`. Nothing outside the profile and vault.

Optional argument: a profile name (`/search alex`). Default: `settings.default_profile`.
Pass it as `--profile <name>` on every command below.

## Steps

1. **Health check.** `uv run jobbot doctor`. If it reports a blocking problem (no model
   loaded, missing profile files), show the one-line fix and stop.
2. **Discover, filter, score, estimate pay.** `uv run jobbot run` (discover → Tier-0 filter →
   scoring → levels.fyi / H-1B salary estimates → digest). This can take several minutes; run
   it in the background and wait for it. Respect rate limits: never run two `jobbot run`s at
   once, never loop it.
3. **Shortlist.** `uv run jobbot postings list --status queued --sort pay --min-pay 0 --limit 20`.
   `--min-pay 0` hides postings whose known pay is under `tc_floor` in the profile's
   `criteria.yaml`; postings with unknown pay stay in the list. For more detail on one:
   `uv run jobbot postings show <id>`.
4. **Report** a short table: id · pay · fit · company · title · location · link. Mark pay
   that is an estimate (not listed on the posting) with `~`. Under it, one line: how many were
   discovered / filtered / queued in this run (from the `jobbot run` output).
5. Offer `/apply <id>` for the top picks, and the dashboard (`uv run jobbot serve`, then
   `/p/<profile>/queue?sort=pay`) for browsing.

## Rules

- Rank by pay first, fit second. Unknown pay sorts last; never drop it silently.
- Don't invent pay. Only show what `postings list` / `postings show` print.
- Don't change `criteria.yaml` or settings without the user asking.
