# Architecture

## Pipeline

```
 discover ──> filter (code) ──> score (model) ──> queue ──> you ──> apply ──> record
   │             │                  │               │                 │
 sources      rejected_filter   below_threshold   salary          applications
 (ATS feeds,                    score_failed      estimates       (state machine,
  aggregators,                                    (levels.fyi,     screenshots)
  LinkedIn/Indeed*)                                H-1B LCA)
```

Each stage is a module that reads and writes one SQLite database per profile
(`profiles/<name>/data/jobbot.db`). No stage calls the next one directly, so every stage can
be re-run on its own from the CLI and is idempotent. `jobbot run` chains
discover → score → salary estimates → digest → inbox sync (skipped without IMAP credentials).
It never applies.

## Stages

| Stage | Module | Model? | Writes |
|---|---|---|---|
| Discover | `jobbot/discover/` (one adapter per source: greenhouse, lever, ashby, workday, smartrecruiters, workable, bamboohr, adzuna, jsearch, linkedin*, indeed*) | no | `postings` (deduped by source id and a fuzzy company+title+location hash), `runs` |
| Company universe | `jobbot/companies/` | no | `company_seeds`, `companies` (which ATS each company uses) |
| Filter | `jobbot/filter.py` | no (Tier 0) | `postings.status` = `filtered` or `rejected_filter` + `reason` |
| Score | `jobbot/score.py` | Tier 1 (local/cheap) | `scores` (fit, reasons, gaps, `prompt_version`); status `queued` / `below_threshold` / `score_failed` |
| Salary | `jobbot/salary/` | no | `salary_estimates` (30-day cache per company+level), `lca_salaries` |
| Digest | `jobbot/digest.py` | no | `<vault>/Jobs/<profile>/YYYY-MM-DD.md` |
| Review | `jobbot/web/`, `jobbot/reviews.py` | no | `reviews` (star / dismiss / applied / status / note, append-only) |
| Apply | `jobbot/apply/` (driver + forms engine + Greenhouse/Lever/Ashby quirks + experimental generic) | Tier 1-3 only for unknown questions, drafted answers, cover letters | `applications`, `data/receipts/<id>/` |
| Record | `jobbot/records.py` | no | `application_records`, `data/resumes/` |
| Replies | `jobbot/replies.py`, `jobbot/apply/inbox.py` | only for ambiguous mail | `replies`, `reply_sync` |
| Email drafts | `jobbot/outreach.py` | no | `data/drafts/<id>-<to>.eml` |

\* off by default, read-only.

## The apply state machine

```
approved -> filling -> awaiting_final_confirm -> confirmed -> submitting -> submitted
              |               |                                   '-> failed
              '-> needs_human '-> cancelled / failed (tab closed before submit)
                    |               |
                    '---------------'-> submitted (you submitted in the bot's window)
```

`approved` comes only from the dashboard's **Apply with bot**; `confirmed` only from
**Confirm submit** (or `jobbot apply <id> --confirm`). `assert_may_submit()` reads the row
right before the Submit click. Every transition is a conditional `UPDATE ... WHERE status = ?`,
so a cancel that lands mid-fill wins. One worker per profile (file lock), serial,
`max_applications_per_run` per run, `min_seconds_between` apart.

## Models

Every model call goes through `jobbot/models/router.py`: it looks up the task's ladder in the
profile's `models.yaml` (or `config/models.yaml`), loads the prompt from the vault, trims the
input, validates JSON against a pydantic schema, escalates on failure / low confidence, caches
by `(model, prompt_version)`, logs `model_usage`, and enforces the daily USD cap. Providers are
config entries behind two clients: `openai_compat` (oMLX, Ollama, LM Studio, OpenRouter, ...)
and `anthropic`; `claude_code` shells out to `claude -p`.

## Where data goes

See the "Where things live" table in the [README](../README.md#where-things-live).
