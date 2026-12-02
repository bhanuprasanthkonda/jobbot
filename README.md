# jobbot

A local job-search-and-apply bot. It pulls postings straight from company applicant-tracking
systems (Greenhouse, Lever, Ashby, Workday and others), filters them in plain code, scores
them against your resume with a local model, and ranks them by **pay first, then fit**. When
you pick one, it fills the application on the company's own site and **stops before Submit**
until you approve it. Search and apply run as one flow from the dashboard or from Claude Code
(`/search`, `/apply`).

> Screenshots: _queue sorted by pay_ · _job detail with the application record_ · _apply
> hand-off waiting for "Confirm submit"_ (placeholders: add `docs/img/*.png`)

## Safety guarantees

These are enforced in code and covered by tests, not just written down:

- **Nothing is submitted without your click.** The only way into the `approved` state is the
  dashboard's *Apply with bot* button, and the Submit click is gated by `assert_may_submit()`,
  which reads only the database row. No flag, env var or test can widen it
  (`jobbot/apply/__init__.py`).
- **No fabrication.** Tailoring may reorder, rephrase and emphasise. It may not add
  employers, titles, dates, degrees, skills or numbers. A form question the profile can't
  answer stops the application as `needs_human` instead of guessing.
- **Company sites only.** LinkedIn and Indeed are discovery sources (off by default); their
  Easy Apply / Indeed Apply flows are blocked as apply targets.
- **Email is drafts only.** `jobbot draft-email` writes an `.eml` file. jobbot contains no
  code that sends mail, and a test checks for that.
- **Polite to sites.** Every source is rate-limited, backs off on 429/403, and runs one
  browser session at a time.
- **Your data stays local.** Profiles, the SQLite DB, resumes and `.env` live under
  `profiles/<name>/` and are gitignored.

## Quickstart

Requires macOS or Linux, Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/<you>/jobbot && cd jobbot
uv sync
uv run playwright install chromium
uv run jobbot profile init alex          # creates profiles/alex/ from the templates
```

Then:

1. Fill in `profiles/alex/profile.md`, `screening_answers.md` and `base_resume.md`, drop
   your resume at `profiles/alex/resume.pdf`, and edit `criteria.yaml` (titles, locations,
   `salary_floor`, `tc_floor`).
2. Pick a model mode in `profiles/alex/models.yaml` (see [Model routing](#how-model-routing-keeps-cost-near-0))
   and put the keys it needs in `profiles/alex/.env` (template: `.env.example`).
3. Check everything: `uv run jobbot --profile alex doctor`.
4. Run a search and open the dashboard:

```bash
uv run jobbot --profile alex run
uv run jobbot serve        # http://127.0.0.1:8787
```

Set `default_profile: alex` in `config/settings.yaml` to drop the `--profile` flag.

### With Claude Code

Open the repo in [Claude Code](https://claude.com/claude-code). Two project skills ship in
`.claude/skills/`:

| Command | What it does |
|---|---|
| `/search` | `doctor` → `run` (discover, filter, score) → `salary backfill` → a shortlist ranked by pay, then fit |
| `/apply <id>` | reads the posting, optionally tailors the resume within the no-fabrication rules, previews the form fill (`--dry-run`), hands you the *Apply with bot* → *Confirm submit* clicks, then checks the application record |

The skills only drive the CLI below; the safety rules above apply to them unchanged.

## Commands

| Command | |
|---|---|
| `jobbot doctor` | check vault, prompts, profile, model endpoint, keys, Playwright, DB |
| `jobbot run [--all]` | discover → filter → score → digest (never applies) |
| `jobbot discover` / `score` / `digest` | run one stage |
| `jobbot serve [--share]` | dashboard: queue, shortlist, applied, dismissed, stats, usage, settings |
| `jobbot postings list [--sort fit\|pay] [--min-pay N]` | table of postings; `--min-pay 0` uses `tc_floor` |
| `jobbot postings show <id>` | one posting in full: URLs, pay, fit, description, record |
| `jobbot apply <id> --dry-run` | fill the form in a visible browser, screenshot, never submit |
| `jobbot apply --worker` / `--confirm` / `--cancel` | the apply worker (the dashboard starts it) |
| `jobbot record <id> [--resume f] [--version v] [--cover-letter f]` | write the application record for a posting you applied to by hand |
| `jobbot draft-email <id> --to addr [--name n]` | recruiter email draft (.eml, resume attached); off unless `recruiter_drafts: true` |
| `jobbot salary backfill` / `lookup` / `stats` / `update-lca` | levels.fyi and H-1B LCA pay estimates |
| `jobbot companies build` / `resolve` / `stats` / `add` | the company universe and its ATS feeds |
| `jobbot sources enable\|disable\|status\|probe` | discovery source switches |
| `jobbot inbox sync` | read a dedicated bot inbox (read-only) and suggest rejected / interview / received |
| `jobbot schedule install\|uninstall\|status` | macOS launchd schedule for `jobbot run --all` |
| `jobbot browser login --source linkedin\|indeed` | log in yourself for the read-only LinkedIn/Indeed adapters |
| `jobbot profile init <name>` · `migrate` · `usage` · `config show` | setup and housekeeping |

`dashboard.command` and `search.command` are double-click wrappers for macOS.

## Configuration

- `config/settings.yaml` (bootstrap): `vault_path` (default `vault`, the folder in this
  repo), port, dashboard sharing. Preferences such as `default_profile`, `score_threshold`,
  `confirm_before_submit`, source switches and `recruiter_drafts` are seeded from
  `config/defaults/settings.yaml` into `<vault>/Config/settings.yaml`. Edit that copy.
- `profiles/<name>/`: `profile.md` (form answers), `screening_answers.md`,
  `base_resume.md`, `resume.pdf`, `criteria.yaml` (what to look for), `models.yaml` (how to
  route models), `.env` (keys), `data/` (DB, receipts, resumes, drafts). Only
  `profiles/example/` is tracked.
- `vault/`: runtime prompts (`Prompts/Runtime/*.md`, versioned via frontmatter) and profile
  templates. Point `vault_path` at an Obsidian vault to edit prompts there. Any prompt your
  vault lacks falls back to the bundled copy.
- Pay-first ranking: `salary_floor` in `criteria.yaml` is a hard filter on a posting's own
  listed salary. `tc_floor` is your total-comp target: it drives the dashboard's
  *pay ≥ target* filter and `--min-pay`, and never drops a posting. The pay figure is the
  higher of the listed top of range and the levels.fyi / H-1B estimate midpoint. Unknown pay
  sorts last and is never hidden.

## How it works

```
 company ATS feeds ─┐
 aggregator APIs  ──┼─> discover ─> filter (code) ─> score (local LLM) ─> queue ──> you
 LinkedIn/Indeed* ──┘                                                       │
                                     salary estimates (levels.fyi, H-1B) ───┤
                                                                            v
           record <── submit <── "Confirm submit" <── fill form (Playwright) <── "Apply with bot"
```

Each stage is a separate module that reads and writes one SQLite database per profile, so
any stage can be re-run on its own and is idempotent. Discovery adapters return one
`RawPosting` shape and dedupe across sources. The filter (`jobbot/filter.py`) is plain code:
salary regex, location, function buckets, seniority bands, exclusions. Most postings stop
there and never reach a model. Scoring sends a trimmed posting plus a cached ~400-token
resume summary and gets strict JSON back. The apply engine (`jobbot/apply/`) fills
Greenhouse, Lever and Ashby forms with deterministic selectors, uses a model only to map
unknown questions to profile fields, and has an experimental generic engine for other
non-Workday sites. Every applied posting gets an **application record**: a JD snapshot, the
posting URL, the exact resume file (content-addressed in `data/resumes/`, so old versions are
never overwritten) with a version label, the cover letter if one was sent, and the submit
time. The record shows on the card and the job page.

\* LinkedIn/Indeed adapters are read-only and off by default.

### How model routing keeps cost near $0

Every model call goes through `jobbot/models/router.py`, which picks the cheapest tier that
can do the task (`config/models.yaml`):

| Tier | Used for |
|---|---|
| 0: code | filtering, salary parsing, dedupe, known form selectors, reply classification by phrase |
| 1: local / cheap model | fit scoring, requirement extraction, mapping a form question to a profile field |
| 2: Haiku-class | JSON repair, answer validation, "is this a confirmation page?" |
| 3: Sonnet-class | tailoring, cover letters, driving unusual forms |

- `mode: local_only` (default): only a local OpenAI-compatible server (oMLX, Ollama,
  LM Studio). **$0.** A task the local model can't do goes to `needs_human`; nothing falls
  through to a paid API.
- `mode: cloud`: cheap models for volume and Sonnet-class only for tailoring/forms. The
  `budgets.daily_usd_cap` is enforced in the router.
- `mode: hybrid`: local first, escalating on schema failure or `confidence < 0.6`.

Token rules the router enforces: trimmed inputs (title, company, requirements, first 1,500
chars), JSON-schema outputs, prompt caching on Claude calls, and results cached by
`(model, prompt_version)` so nothing is computed twice. Usage and estimated cost per call
land in `model_usage`; the dashboard's *Usage* page shows spend per day.

## Development

```bash
uv run pytest            # recorded fixtures only, no live network
uv run ruff check . && uv run ruff format --check .
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and the project rules in [CLAUDE.md](CLAUDE.md).

## Known issues

- Workday and account-walled portals are not apply targets; the bot hands you the link.
- The generic (non-Greenhouse/Lever/Ashby) form engine is experimental and always waits for
  *Confirm submit*.
- Pay estimates are advisory: levels.fyi ranges are per company and level, not per posting.
- Scheduling (`jobbot schedule`) and notifications are macOS-only.

## License

[MIT](LICENSE)
