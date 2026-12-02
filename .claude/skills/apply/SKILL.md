---
name: apply
description: Prepare and apply to one jobbot posting - tailor the resume within never-fabricate rules, fill the company's ATS form with jobbot's apply-with-bot flow, stop before Submit for the human, then write the application record. Use when the user types /apply <posting id> or asks to apply to a posting from the jobbot queue.
---

# /apply <posting id>: prepare, fill, stop for the human, record

Follow [docs/RULES.md](../../../docs/RULES.md), especially rules 1 (approval), 2 (no
fabrication), 3 (company sites only), 4 (proof of submission) and 7 (email drafts only).
This skill gets everything ready and hands the final clicks to the user. Never click
*Apply with bot*, *Confirm submit* or a site's Submit yourself, never run
`jobbot apply <id> --confirm` unless the user says so in chat for that posting, and never
approve on the user's behalf.

**Reads:** the posting (`jobbot postings show`), `profiles/<name>/base_resume.md`,
`profile.md`, `screening_answers.md`, `resume.pdf`.
**Writes:** `profiles/<name>/data/tailored/<id>-<date>_<label>.md` (only if tailoring; the user
exports the PDF next to it), `data/receipts/<id>/dry_run.png` (dry run), the application record
(`application_records` + a copy in `data/resumes/`, via the bot or `jobbot record`), and
`data/drafts/<id>-<to>.eml` only if the user asks for a recruiter email. It never edits
`base_resume.md`, `profile.md` or settings.

Argument: a posting id from `/search` or the dashboard. Optional `--profile <name>`.

## 1. Read the posting
`uv run jobbot postings show <id>` → title, company, URLs, pay, fit + gaps, description,
and `bot can apply:` (a form URL, or "no").
- Source is LinkedIn Easy Apply or Indeed Apply only → stop: apply on the company's own site
  (hard rule 3).
- Already applied (the output shows an `applied ... with ...` line) → stop and say so.

## 2. Tailor the resume (optional, never fabricate)
Ask once: "Use your standard resume, or tailor one for this posting?" Default: standard.

If tailoring:
- Source of truth: `profiles/<name>/base_resume.md` and `profiles/<name>/profile.md`. You
  may reorder, rephrase, and choose which true bullets to emphasise for the posting. You may
  **not** add employers, titles, dates, degrees, certifications, skills, tools or numbers
  that are not already in those files. A requirement the resume doesn't support stays a gap.
  Say which gaps you left alone.
- Save as a new file, never overwrite an old one:
  `profiles/<name>/data/tailored/<id>-<YYYY-MM-DD>_<label>.md`. Show the user a short diff of
  what changed against the base resume.
- The user exports it to PDF with the same base name
  (`.../tailored/<id>-<YYYY-MM-DD>_<label>.pdf`). The apply worker uploads the newest
  `tailored/<id>-*.pdf` for this posting, falling back to `profiles/<name>/resume.pdf`.

## 3. Preview the fill (no submit)
If `bot can apply` shows a URL: `uv run jobbot apply <id> --dry-run`. A browser fills the
form, takes a screenshot, and prints every field with its value and source. It never submits.
Show the user:
- every field marked `!`, and every free-text or screening answer the bot drafted, as
  *question → proposed answer*;
- any question the profile can't answer. Never guess work authorisation, sponsorship,
  salary or EEO answers. Missing → the user answers, or the application is `needs_human`.

If the bot can't apply here (Workday, a custom portal, an account wall), say so and give the
apply URL so the user can do it by hand. Then go to step 5.

## 4. Hand over for approval and submit
Tell the user:
1. Run the dashboard if it isn't running (`uv run jobbot serve`) and open the card
   (`/p/<profile>/job/<id>`).
2. Click **Apply with bot**. That click is the approval. The worker fills the form in a
   visible browser and stops at **awaiting final confirm**.
3. Check the filled form and the drafted answers on the card, edit them if needed, then
   click **Confirm submit**. Or click Submit in the bot's browser window yourself.

Wait until the user says it's submitted. Then check `uv run jobbot postings show <id>`:
the `applied ... with <resume version>` line means jobbot saw the confirmation and wrote the
record. A form still on screen is not a submission. Never mark it applied on someone's
word alone if the page still shows the form.

## 5. Application record (always)
Every application ends with a record: JD snapshot, posting URL, the exact resume file and a
version label, cover letter if any, and submitted_at.
- Bot path: written automatically on submit.
- User applied by hand (step 3 fallback): once they confirm it went through, run
  `uv run jobbot record <id> --resume <exact PDF they uploaded> --version <label>`
  (add `--cover-letter <file.txt>` if they sent one). Resume files are copied into
  `data/resumes/` under a content hash, so old versions are never overwritten.

## 6. Recruiter email (optional, off by default)
Only if the user asks, and only if `recruiter_drafts: true` in settings:
`uv run jobbot draft-email <id> --to <recruiter email> --name "<recruiter name>"` writes an
`.eml` draft with the recorded resume attached. jobbot has no code that sends email. The user
opens the draft in their mail app, reads it, and sends it.

## Report
One or two lines: what was submitted (or what's waiting on the user), the resume version,
and the record status.
