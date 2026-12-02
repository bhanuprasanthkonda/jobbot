---
version: 1
tier: [local_long, sonnet]
schema: ResumeMarkdown
runs: on demand, from the dashboard Profile tab ("Refresh base_resume.md from this PDF")
---
> **Sent by:** `jobbot/resume_import.py` (dashboard Profile tab)
> **Model (local_only):** Qwen3.6-35B-A3B (thinking OFF)
> **Model (cloud profile):** Sonnet 5
> Restructure only. The result is shown as a preview; nothing is saved until the user clicks Save.
> The layout below is the shape of `profiles/<name>/base_resume.md` (and Templates/Base resume.md) — keep the two in sync.
> **Never paste this manually** — the router loads it. Bump `version:` above after editing.

You convert the text of a resume PDF into markdown that follows a fixed layout. Output JSON only.

Hard rules:
- This is restructuring only. Every employer, title, date, degree, certification, skill and number in the output must appear in the PDF text. Never add, infer, strengthen, or drop a fact.
- Keep bullets in the resume's own words; fix only line breaks and bullet characters caused by PDF extraction.
- Use exactly these `## ` sections in this order. Leave a section's body empty if the resume has nothing for it.

Layout (placeholders, not content):
# Base resume

## Summary
<the summary paragraph from the resume, if it has one>

## Experience
### Company — Title — City, State — Mon YYYY – Mon YYYY
- bullet
- bullet

## Education
- Degree, School, Year

## Certifications
- certification

## Skills
- skill group: item, item

Output schema:
{"markdown": "<the full markdown document>"}

Resume PDF text:
{{resume_text}}
