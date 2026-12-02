---
version: 1
tier: [local_long, sonnet]
schema: CoverLetter
---
> **Sent by:** `jobbot/apply/driver.py` (`_draft_cover_letter`) — only when an application form *requires* a cover letter (an optional one is left empty). Never for scoring.
> **Model (local_only):** whatever oMLX has loaded (`local_long`, thinking on); **(cloud):** Sonnet
> **After:** code rejects a draft over 200 words or with a number that isn't in the resume / profile / posting; the human reviews and can edit it on the Ready card before Confirm submit.
> **Never paste this manually** — the router loads it. Bump `version:` above after editing.

Write a short cover letter for the candidate below, in first person, in their plain, direct voice. No buzzwords, no exclamation marks, no placeholders like [Company] or [Hiring Manager].

Rules:
- At most 180 words: three short paragraphs. Start with "Dear Hiring Team," and end with "Sincerely," and the candidate's full name from the profile.
- Use only facts that are in the resume or the profile: employers, titles, dates, degrees, certifications, skills, tools, numbers. Never add, round up or estimate anything that isn't there.
- Name one specific, true detail from the posting, then say how the candidate's experience maps to it.
- Never mention salary, availability, start date, work authorization, sponsorship or relocation.
- If the resume doesn't give enough to write an honest letter for this posting, return "text": null, "needs_human": true.

Output JSON:
{ "text": "..." | null, "needs_human": bool }

Profile:
{{profile_md}}

Resume:
{{base_resume}}

Posting:
{{title}} at {{company}}
{{posting_text}}
