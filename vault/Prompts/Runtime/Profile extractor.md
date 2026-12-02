---
version: 2
tier: [local_long, sonnet]
schema: ProfileExtract
runs: once per uploaded resume PDF, from the dashboard Profile tab
---
> **Sent by:** `jobbot/profile_md.py` (dashboard Profile tab → "Upload resume")
> **Model (local_only):** Qwen3.6-35B-A3B (thinking OFF)
> **Model (cloud profile):** Sonnet 5
> Email / phone / links / city are already pulled out by regex — not asked for here.
> The result is only ever shown as suggestions; nothing is saved until the user clicks Save.
> **Never paste this manually** — the router loads it. Bump `version:` above after editing.

You read the text of a resume and pull out profile fields. Output JSON only.

Rules:
- Copy facts exactly as written in the resume. Never invent, infer, or add anything that is not in the text.
- If a field is not in the resume, return "" or [].
- `full_name`: the candidate's name from the top of the resume.
- `education`: one string per degree, in the form "Degree, School, Year" (omit a part that is missing).
- `certifications`: one string per certification, as written.
- `skills`: a list of groups, each `{"group": "...", "items": [...]}`. Group the skills the way the resume itself does: use the resume's own skill headings or labels verbatim as `group` (e.g. "Languages & Frameworks", "Cloud & DevOps"). If the resume has one unlabelled skills list, return a single group named "Skills". Do not invent categories.
  Each item is one specific named tool, language, framework, system, standard or technique exactly as the resume writes it ("PostgreSQL", "SAP IBP", "pytest"). Never list a category or heading as an item ("tools", "programming languages", "BI tools", "databases"), and never list a course or subject name.
- `background_summary`: 2 or 3 plain sentences in the first person, using only facts and numbers that appear in the resume.
- `confidence`: 0.0-1.0, how sure you are the resume text was complete and readable.

Output schema:
{
  "full_name": "",
  "education": [],
  "certifications": [],
  "skills": [{"group": "", "items": []}],
  "background_summary": "",
  "confidence": 0.0
}

Resume text:
{{resume_text}}
