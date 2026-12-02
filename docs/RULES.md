# Rules

These apply to the code, to anyone running jobbot, and to Claude Code sessions driving it
(the `/search` and `/apply` skills included). Rules 1, 3, 6 and 7 are enforced in code and tests;
none of them can be turned off by a flag, env var, setting or test.

## Applying
1. **Never submit without explicit human approval.** The only way into `approved` is the
   dashboard's **Apply with bot** click. With `confirm_before_submit: true` (the default), and
   always when the bot drafted a free-text answer or the site is experimental, the Submit click
   also needs `confirmed`: the **Confirm submit** click, or `jobbot apply <id> --confirm`.
   `assert_may_submit()` in `jobbot/apply/__init__.py` checks the row right before clicking.
   Claude Code never clicks either button, never runs `--confirm`, never turns
   `confirm_before_submit` off, and never submits a form itself, unless the user asks for that
   specific posting in chat.
2. **Never fabricate.** Tailoring may reorder, rephrase and emphasise what is in
   `base_resume.md` / `profile.md`. It may not add employers, titles, dates, degrees,
   certifications, skills, tools or numbers. A form question the profile can't answer stops the
   application as `needs_human`. Never guess work authorisation, sponsorship, salary or EEO
   answers.
3. **Company sites only.** LinkedIn and Indeed are discovery sources (off by default). Never
   apply through LinkedIn Easy Apply or Indeed Apply; they are blocked as apply targets.
4. **A submission needs proof.** It counts as submitted only on a confirmation page or a
   confirmation email, never because a form "looks done". A tab or window still showing the
   form is not submitted.

## Records
5. **Every application gets a record**: JD snapshot, posting URL, the exact resume file and a
   version label, the cover letter if one was sent, and `submitted_at`
   (`application_records` table). Bot submissions write it automatically; hand submissions use
   `jobbot record <id> --resume <file> --version <label>`.
6. **Never overwrite an old resume.** Records point into `data/resumes/<sha256[:12]>-<name>`;
   tailored resumes are new dated files under `data/tailored/`.

## Email
7. **Drafts only.** `jobbot draft-email` writes an `.eml` file (off unless
   `recruiter_drafts: true`). There is no mail-sending code in jobbot; the user reviews and
   sends from their own mail app. The bot inbox (`jobbot inbox sync`) is read-only.

## Data and secrets
8. **Secrets only in `profiles/<name>/.env`** (gitignored). Never log or print API keys or the
   IMAP password, never put them in URLs, YAML or prompts.
9. **Never commit personal data**: `profiles/<name>/` (except `profiles/example/`), any
   `data/` folder, `.env`, resume PDFs. Before a push:
   `git ls-files | grep -Ei '\.env$|/data/|\.pdf$'` must print nothing.

## Sites
10. **Be polite.** Rate-limit every source, honour robots.txt when scraping, back off on
    429/403, one browser session at a time, never parallel sessions against LinkedIn or Indeed.

## Models and cost
11. **Code before models.** If it can be a regex or a lookup, it is not an LLM call. Every
    model call goes through `jobbot/models/router.py`; prompts load from
    `vault/Prompts/Runtime/*.md` (never hardcoded in Python). In `mode: local_only` no paid API
    is ever called; `budgets.daily_usd_cap` is enforced in other modes.
