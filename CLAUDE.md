# jobbot: project rules

## What this is
A local job-search-and-apply bot (see README.md). User-specific state lives under
`profiles/<name>/`; `--profile` / `JOBBOT_PROFILE` selects it. Runtime prompts live in the
vault (`vault/` in this repo by default, or any folder set as `vault_path`).

## Hard rules
1. **Never submit an application without an explicit approval in the review queue.** No flag,
   env var, or test may bypass this. `apply` refuses any posting whose status is not
   `approved` / `confirmed`. Claude Code sessions never click Submit or run
   `jobbot apply --confirm` unless the user asks for that posting in chat.
2. **Never fabricate on a resume or form.** Tailoring reorders, rephrases, and emphasises; it
   never adds employers, titles, dates, degrees, certifications, skills, or metrics that are
   not in the base resume or profile. If a form asks for something the profile doesn't have,
   mark the application `needs_human` and stop.
3. **Never apply through LinkedIn Easy Apply or Indeed Apply.** Those sources are discovery
   only. Apply only on the company's ATS / careers site.
4. **Runtime prompts load from the vault**, `Prompts/Runtime/*.md`, at startup (bundled copy
   as fallback). Do not hardcode prompt text in Python. Prompt files carry a `version:`.
5. **Secrets only in `.env`** (gitignored). Never log API keys, never commit `data/` or
   `profiles/<name>/` other than `profiles/example/`.
6. **Respect sites.** Rate-limit every source, honour robots.txt for scraping, back off on
   429/403. Never run parallel sessions against LinkedIn or Indeed.
7. **Never send email.** Recruiter emails are `.eml` drafts the user sends themselves.
8. **Every application gets a record**: JD snapshot, posting URL, exact resume file + version,
   cover letter if any, submitted_at. Never overwrite an old resume file.

## Model routing
Every LLM call goes through `jobbot/models/router.py`; no module imports an LLM client
directly. Tier 0 (code) first: if it can be a regex or a lookup, it is not an LLM call.
Then the cheapest model that can do the task (`config/models.yaml`, a profile's
`models.yaml` overrides). Escalate only on schema failure, `confidence < 0.6`, or a task
listed for a higher tier. Trim inputs, JSON outputs, cache by `(model, prompt_version)`,
log usage to `model_usage`, and enforce `budgets.daily_usd_cap`. In `local_only` the router
never calls a paid API.

## Code conventions
- Python 3.12, `uv`, `ruff` (lint + format), `pytest`. Type hints everywhere; `pydantic`
  models for data crossing stage boundaries.
- Every stage is idempotent and re-runnable from the CLI. Stages communicate only via SQLite.
- Tests use recorded fixtures, never live network calls.
- Keep README.md in step with the code in the same commit.
