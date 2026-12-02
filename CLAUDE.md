# jobbot: rules for Claude Code

A local job search and apply bot. See README.md for setup and the "Where things live" map,
docs/ARCHITECTURE.md for the pipeline. Use the `/search` and `/apply` skills
(`.claude/skills/`) for job work.

## Non-negotiable (full text and enforcement: docs/RULES.md)
- **Never submit without explicit approval.** Never click *Apply with bot*, *Confirm submit*
  or a site's Submit button, never run `jobbot apply --confirm`, and never turn off
  `confirm_before_submit`, unless the user asks for that specific posting in chat.
- **Never fabricate** on a resume, cover letter or form. Reorder, rephrase, emphasise only.
  If the profile can't answer, it's `needs_human`. Never guess work authorisation,
  sponsorship, salary or EEO answers.
- **No LinkedIn Easy Apply or Indeed Apply.** Apply only on the company's own site.
- **Secrets only in `profiles/<name>/.env`.** Never print, log or commit them. Never commit
  `profiles/<name>/` (except `example/`), `data/`, or PDFs.
- **Recruiter emails are drafts only** (`jobbot draft-email` → `.eml`). Never send mail.
- **Every application gets a record** (JD, URL, exact resume + version, cover letter); never
  overwrite an old resume file.

@docs/RULES.md

## Code conventions
- Python 3.12, `uv`, `ruff` (lint + format, line length 110), `pytest` with recorded fixtures
  only, no live network in tests.
- Type hints everywhere; pydantic models for data crossing stage boundaries.
- Stages are idempotent CLI commands that talk only through SQLite; schema changes are new
  numbered files in `jobbot/migrations/`.
- Code before models: a regex or lookup beats an LLM call. Every model call goes through
  `jobbot/models/router.py`; prompts live in `vault/Prompts/Runtime/*.md` with a `version:`,
  never in Python.
- Update README.md in the same commit when behaviour changes. Run
  `uv run ruff check . && uv run pytest` before committing.
