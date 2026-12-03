# jobbot

jobbot is a job search and apply bot that runs on your own machine. It pulls postings
directly from company applicant-tracking systems (Greenhouse, Lever, Ashby, Workday and
others). It filters them in plain code, scores them against your resume with a model (a free
local one by default), and ranks them **pay first, then fit**. When you pick a posting, it
fills the application on the company's own site and **stops before Submit** until you approve
it. You can drive it from the web dashboard, the CLI, or Claude Code (`/search`, `/apply`).

![Queue sorted by pay, with a filled application waiting for Confirm submit](docs/img/queue.png)
*The queue, sorted by pay. The bot has filled the top posting's form and lists every field
it set and where the value came from. Nothing is sent until you click **Confirm submit**.*

![Job page with its application record](docs/img/record.png)
*An applied job's record: when it was submitted, the posting URL, the exact resume version
sent, and a snapshot of the JD.*

<sub>Screenshots use a demo profile with made-up companies and contact details.</sub>

**Docs:** [Rules](docs/RULES.md) · [Architecture](docs/ARCHITECTURE.md) ·
[Contributing](CONTRIBUTING.md) · [Claude Code rules](CLAUDE.md)

## Safety guarantees

The full list is in [docs/RULES.md](docs/RULES.md). The ones that matter most:

- **Nothing is submitted without your click.** Only the dashboard's *Apply with bot* button
  moves a posting to `approved`. By default (`confirm_before_submit: true`), the bot also
  waits for *Confirm submit* after you've seen the filled form. That wait always applies when
  the bot drafted a free-text answer or the site is experimental. `assert_may_submit()`
  checks the database row right before the Submit click (`jobbot/apply/__init__.py`, covered
  by tests).
- **No fabrication.** Tailoring may reorder, rephrase and emphasise. It may not add
  employers, titles, dates, degrees, skills or numbers. When the profile can't answer a
  question, the application stops as `needs_human`.
- **Company sites only.** LinkedIn and Indeed are read-only discovery sources and are off by
  default. Their Easy Apply and Indeed Apply flows are blocked as apply targets.
- **Email drafts only.** `jobbot draft-email` writes an `.eml` file for you to send. jobbot
  has no code that sends mail, and a test checks that.
- **Your data stays local and out of git.** See [Where things live](#where-things-live).

## Quickstart

Requirements: macOS or Linux, Python 3.12, [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/bhanuprasanthkonda/jobbot && cd jobbot
uv sync
uv run playwright install chromium
uv run jobbot profile init alex --models local   # or: --models cloud | claude-code
```

`--models` picks how scoring and form-filling get a model. You can switch later by editing
`profiles/alex/models.yaml`:

| `--models` | What it uses | Cost | You need |
|---|---|---|---|
| `local` (default) | a model server on your machine: oMLX, Ollama, LM Studio (any OpenAI-compatible URL) | $0 | the server running; set `base_url` (and `OMLX_API_KEY` in `.env` if your server wants one) |
| `cloud` | Gemini Flash-Lite via OpenRouter for volume, Claude via the Anthropic API for quality | cents per day, capped by `daily_usd_cap` | `OPENROUTER_API_KEY` and `ANTHROPIC_API_KEY` in `.env` |
| `claude-code` | your Claude subscription through the Claude Code CLI (`claude -p`) | no per-token bill (uses your plan's limits) | `claude` installed and logged in; slower, one CLI call per task |

1. **Fill in your profile.**
   - `profiles/alex/profile.md`: contact details and form answers.
   - `profiles/alex/screening_answers.md`: answers to common screening questions.
   - `profiles/alex/base_resume.md`: your resume as text. It is the source of truth for
     tailoring.
   - `profiles/alex/resume.pdf`: the file the bot uploads. You add this one yourself.
   - `profiles/alex/criteria.yaml`: titles, seniority, locations, `salary_floor`,
     `tc_floor`, exclusions and search queries.
2. **Add keys** your model choice needs to `profiles/alex/.env` (nothing for `claude-code`).
3. **Check:** `uv run jobbot --profile alex doctor`. Fix every `FAIL`; `--` lines are optional.
4. **Companies.** The bot reads job boards company by company. A starter set of public boards
   ships in `config/defaults/sources.yaml` (`companies:`), so the first run already finds
   jobs. To add one: `uv run jobbot companies add "Acme" --website https://acme.com`, then
   `uv run jobbot companies resolve --source manual`. To build a large list (thousands of companies from
   levels.fyi, YC and H-1B filings, slow and rate-limited, run it in the background):
   `uv run jobbot companies build && uv run jobbot companies resolve`.
5. **Migrate, search and open the dashboard:**

```bash
uv run jobbot --profile alex migrate
uv run jobbot --profile alex run
uv run jobbot serve          # http://127.0.0.1:8787
```

To drop `--profile`, set `default_profile: alex` in `vault/Config/settings.yaml` (created on
first run) or export `JOBBOT_PROFILE=alex`. `profiles/example/` is a template: the dashboard
and `run --all` skip it.

## Using it from Claude Code

Open the repo in [Claude Code](https://claude.com/claude-code). `CLAUDE.md` loads the
[rules](docs/RULES.md) automatically, and two project skills ship in `.claude/skills/`:

| Skill | What it does | Reads | Writes |
|---|---|---|---|
| `/search [profile]` | `doctor` → `run` → a shortlist ranked by pay, then fit | profile files, public job feeds | the profile DB (postings, scores, salary cache), the digest note |
| `/apply <id>` | shows the posting, can tailor the resume without adding anything new, previews the form fill (`--dry-run`), hands you the *Apply with bot* → *Confirm submit* clicks, checks the record | the posting, `base_resume.md`, `profile.md`, `screening_answers.md` | `data/tailored/<id>-<date>_<label>.md` (you export the PDF), dry-run screenshot, the application record; a `.eml` draft only if you ask |

The skills only call the CLI below, and they never submit, approve or send anything for you.

## Commands

Every command takes `--profile <name>` (or `JOBBOT_PROFILE`).

| Command | What it does |
|---|---|
| `jobbot doctor` | checks the vault, prompts, profile, model endpoint, keys, Playwright and DB |
| `jobbot migrate` | applies pending SQL migrations to the profile DB |
| `jobbot run [--all]` | discover → filter → score → salary estimates → digest → inbox sync. Never applies |
| `jobbot discover` / `score` / `digest` | runs one stage |
| `jobbot serve [--share] [--reload]` | dashboard: queue, shortlist, applied, dismissed, all, stats, usage, settings |
| `jobbot postings list [--status s] [--sort fit\|pay] [--min-pay N] [--csv]` | table of postings. `--min-pay 0` means "use `tc_floor`". Unknown pay is never hidden |
| `jobbot postings show <id>` | one posting in full: URLs, whether the bot can apply, pay, fit, description, record |
| `jobbot apply <id> --dry-run` | fills the form in a visible browser and takes a screenshot. **Never submits** |
| `jobbot apply --worker` | processes dashboard-approved postings (the dashboard starts it) |
| `jobbot apply <id> --confirm` / `--cancel` | confirms or cancels a posting that is waiting for you |
| `jobbot record <id> [--resume f] [--version v] [--cover-letter f] [--replace]` | writes the application record for a posting you applied to yourself, and marks it applied |
| `jobbot draft-email <id> --to addr [--name n]` | recruiter email draft (`.eml`, resume attached). Off unless `recruiter_drafts: true` |
| `jobbot salary backfill` / `lookup` / `stats` / `update-lca` | levels.fyi and H-1B LCA pay estimates |
| `jobbot companies build` / `resolve` / `stats` / `add` | which companies to crawl and which ATS each one uses |
| `jobbot sources enable\|disable\|status\|probe` | discovery source switches |
| `jobbot inbox sync [--days N] [--dry-run]` | reads a dedicated bot inbox (read-only) and suggests rejected / interview / received |
| `jobbot schedule install\|uninstall\|status` | macOS launchd job for `jobbot run --all` |
| `jobbot browser login --source linkedin\|indeed` | you log in yourself, for the read-only LinkedIn/Indeed adapters |
| `jobbot profile init <name>` · `usage` · `config show` | setup and housekeeping |

`dashboard.command` and `search.command` are double-click wrappers for macOS.

## Configuration

| File | What's in it |
|---|---|
| `config/settings.yaml` | bootstrap only: `vault_path` (default `vault`, the folder in this repo), `port`, dashboard sharing |
| `config/defaults/settings.yaml` | default preferences, copied once to `<vault>/Config/settings.yaml`. Edit that copy: `default_profile`, `score_threshold`, `confirm_before_submit`, `max_applications_per_run`, `min_seconds_between`, source on/off switches, `recruiter_drafts`, `allow_opus` |
| `config/models.yaml` | default model routing (`local_only`). A profile's own `models.yaml` replaces it |
| `config/criteria.yaml` | a shared criteria default (a supply-chain example). Each profile has its own |
| `config/buckets/*.yaml` | keyword lists behind the `functions` in criteria (backend, full_stack, ...) |
| `config/defaults/recruiter_email.md` | the recruiter email template. Override it per profile with `profiles/<name>/recruiter_email.md` |
| `config/employer_aliases.yaml` | company-name aliases for matching H-1B LCA data |

How pay works:
- `salary_floor` (in `criteria.yaml`) is a hard filter on the posting's own listed salary.
- `tc_floor` is your total-comp target. It drives the dashboard's *pay ≥ target* checkbox and
  `--min-pay 0`, and never drops a posting.
- A posting's pay is the higher of its listed top of range and the midpoint of its levels.fyi
  or H-1B estimate.

## Where things live

| Path | What | In git? |
|---|---|---|
| `profiles/<name>/profile.md` | your details and form answers (the single source for form fields) | no |
| `profiles/<name>/screening_answers.md` | answers to common screening questions | no |
| `profiles/<name>/base_resume.md` | your resume as text: what tailoring and scoring read | no |
| `profiles/<name>/resume.pdf` | the default resume the bot uploads | no |
| `profiles/<name>/criteria.yaml` | what to search for, filters, `tc_floor` | no |
| `profiles/<name>/models.yaml` | model mode and routing for this profile | no |
| `profiles/<name>/.env` | API keys and bot-inbox IMAP login (the only place secrets go) | no |
| `profiles/<name>/data/jobbot.db` | SQLite: postings, scores, reviews, applications, **application_records**, salary cache, model usage | no |
| `profiles/<name>/data/receipts/<id>/` | screenshots (`pre_submit`, `post_submit`, `needs_human`, `failed`, `dry_run`) and `cover_letter.txt` | no |
| `profiles/<name>/data/resumes/` | the exact resume behind each record, named `<sha256[:12]>-<file>`, never overwritten | no |
| `profiles/<name>/data/tailored/` | tailored resumes for one posting: `<id>-<date>_<label>.md/.pdf`. The newest PDF is uploaded for that posting | no |
| `profiles/<name>/data/drafts/` | recruiter email drafts (`.eml`) | no |
| `profiles/<name>/data/browser/`, `cache/`, `logs/` | persistent browser profile, download cache, worker logs | no |
| `profiles/example/` | the template `profile init` copies from (software-engineer example) | yes |
| `vault/Prompts/Runtime/*.md` | runtime prompts, one per model task, each with a `version:` | yes |
| `vault/Templates/` | blank profile templates | yes |
| `vault/Config/` | your live preferences (`settings.yaml`, `sources.yaml`, `companies_manual.yaml`) | no |
| `vault/Jobs/<profile>/YYYY-MM-DD.md` | the daily digest note | no |
| `data/logs/` | launchd run logs | no |
| `.claude/skills/` | the `/search` and `/apply` skills | yes |

The prompts in `vault/` are bundled so a fresh clone runs as-is. To edit prompts in an
Obsidian vault instead, point `vault_path` at it. Any prompt your vault doesn't have falls
back to the bundled copy.

**Application records:** every applied posting gets a row in `application_records` with:
- a snapshot of the JD,
- the posting URL,
- the exact resume file and its version label,
- the cover letter, if one was sent,
- `submitted_at` and who recorded it (`jobbot`, you in the bot window, `dashboard`, `cli`).

Records are written automatically on bot submit, on "Mark applied", and by `jobbot record`.
They show on the card and the job page, and in `jobbot postings show <id>`.

## How it works

Each pipeline stage is its own module that reads and writes one SQLite database per profile,
so any stage can be re-run on its own. Discovery adapters hit public ATS JSON endpoints and
aggregator APIs, and dedupe across sources. The filter is plain code: salary regex, location,
function keyword buckets, seniority bands and exclusions. Most postings stop there and never
reach a model. Scoring sends a trimmed posting plus a cached resume summary of about 400
tokens and gets strict JSON back. The apply engine fills Greenhouse, Lever and Ashby forms
with known selectors. It only calls a model to map an unknown question to a profile field or
to draft an answer for you to review. Details are in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### How model routing keeps cost near $0

Every model call goes through `jobbot/models/router.py`, which picks the cheapest tier that
can do the task:

| Tier | Used for |
|---|---|
| 0: code | filtering, salary parsing, dedupe, known form selectors, sorting replies by phrase |
| 1: local / cheap model | fit scoring, requirement extraction, mapping a form question to a profile field |
| 2: Haiku-class | JSON repair, answer checks, "is this a confirmation page?" |
| 3: Sonnet-class | tailoring, cover letters, driving unusual forms |

The three modes:
- `local_only` (default): local models only, **$0**. A task the local model can't do goes to
  `needs_human` and never falls through to a paid API.
- `cloud`: cheap models for volume and Sonnet-class models only where quality matters.
- `hybrid`: local first, escalating on schema failure or `confidence < 0.6`.

In `cloud` and `hybrid`, `budgets.daily_usd_cap` is enforced in the router.

The router also cuts tokens:
- inputs are trimmed to title, company, requirements and the first 1,500 characters,
- outputs follow a JSON schema,
- Claude calls use prompt caching,
- results are cached by `(model, prompt_version)`.

The dashboard's *Usage* page shows tokens and estimated cost per day.

## Development

```bash
uv run pytest            # recorded fixtures only, no live network
uv run ruff check . && uv run ruff format --check .
```

Browser tests need `uv run playwright install chromium`.

## Known issues

- Workday and portals behind an account are not apply targets. The bot gives you the link to
  apply yourself.
- The generic form engine (sites other than Greenhouse, Lever and Ashby) is experimental and
  always waits for *Confirm submit*.
- Pay estimates are advisory: levels.fyi ranges cover a company and level, not one posting.
- The bot does not tailor resumes itself yet. `/apply` (Claude Code) does it, and you export
  the PDF.
- Scheduling (`jobbot schedule`) and desktop notifications only work on macOS.

## License

[MIT](LICENSE)
