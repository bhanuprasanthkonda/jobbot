# Contributing

Thanks for helping. A few things keep this project safe and cheap to run:

1. **Read [CLAUDE.md](CLAUDE.md).** The hard rules (human approval before every submit, no
   fabrication, company sites only, no email sending) are not up for configuration. A PR that
   weakens one won't be merged.
2. **Setup:** `uv sync && uv run playwright install chromium`.
3. **Tests:** `uv run pytest`. Tests use recorded fixtures under `tests/fixtures/`. Add a
   fixture (saved JSON/HTML/.eml) rather than calling a live site. Strip personal data from
   anything you record.
4. **Lint:** `uv run ruff check . && uv run ruff format .` (line length 110).
5. **Prefer code over a model call.** New logic should be Tier 0 (regex, lookup) when it can
   be. A new LLM task needs a prompt file in `vault/Prompts/Runtime/` with a `version:` and a
   ladder in `config/models.yaml`.
6. **New ATS or source:** one adapter module returning `RawPosting`, rate-limited, with a
   fixture-backed test. New apply targets need a quirk module under `jobbot/apply/` and must
   go through the same `assert_may_submit()` gate.
7. **Small PRs**, one change each, README updated in the same PR when behaviour changes.

Never commit `.env`, `profiles/<name>/` (other than `profiles/example/`), `data/`, or resume
PDFs.
