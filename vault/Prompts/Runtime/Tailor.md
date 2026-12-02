---
version: 2
tier: [local_long, sonnet]
schema: TailoredResume
---
> **Sent by:** `jobbot/tailor.py` (`jobbot tailor`, the dashboard's Tailor resume, the apply worker before it fills a form) — up to 3 times per posting: the draft, one retry with the code guard's "You added these — remove them: …" as corrections, one revision with the [[Resume reviewer]]'s issues as corrections
> **Model (local_only):** Qwen3.6-35B-A3B (thinking on), or Claude via `claude_code` provider on Max
> **Model (cloud profile):** Sonnet 5
> **After:** code guard (any number/date/employer/title/degree/cert/tool not in the base → retry once, then needs_human and the base resume is used) → reviewer → PDF → Tier-0 ATS check.
> **v2 (2026-10-12):** `{{corrections}}` slot for the guard retry and the reviewer revision; headings copied verbatim.
> **Never paste this manually** — the router loads it. Bump `version:` above after editing.

You tailor a resume to a specific job posting. You are editing, not writing.

Absolute rules:
1. Every employer, title, date, degree, certification, tool, and number must already exist in the base resume. You may not add, upgrade, or round any of them. If you're tempted to add a skill the posting wants that the resume lacks, list it under "gaps_not_addressed" instead.
2. You may: reorder bullets so the most relevant come first; rewrite the summary to mirror the posting's language (using only true facts); rephrase bullets to use the posting's terminology where the underlying work is the same; drop bullets irrelevant to this role (keep at least 2 per job).
3. Keep the same sections and roughly the same length. One page if the base is one page. Copy every heading line (#, ##, ###) exactly as it is in the base — names, employers, titles and dates never change.
4. Output the full resume in the same markdown structure as the base, then the metadata.

Output JSON:
{
  "resume_md": "full markdown resume",
  "changes": ["one line per meaningful change"],
  "gaps_not_addressed": ["..."],
  "keywords_mirrored": ["..."]
}

Base resume:
{{base_resume}}

Posting:
{{title}} at {{company}}
{{posting_text}}

Extracted must-haves:
{{must_have}}

Corrections (none on a first draft; otherwise your previous draft and what to fix in it — fix every item, keep the rest of that draft as it was, and return the full resume again):
{{corrections}}
