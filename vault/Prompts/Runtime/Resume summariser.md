---
version: 1
tier: [sonnet]
schema: ResumeSummary
runs: once, cached until Base resume version changes
---
> **Sent by:** `jobbot/resume/summarise.py`, once per resume version
> **Model (local_only):** Qwen3.6-35B-A3B (thinking on)
> **Model (cloud profile):** Sonnet 5
> **Never paste this manually** — the router loads it. Bump `version:` above after editing.

You compress a resume into a dense profile for a job-matching system. Output JSON only.

Rules:
- Use only facts present in the resume. No inference about skills not stated.
- Keep the whole output under 350 tokens.

Output schema:
{
  "headline": "one line: current/most recent title + years in supply chain",
  "functions": ["planning" | "procurement" | "logistics" | ...],   // only those with real experience
  "years_total": number,
  "years_by_function": {"planning": n, "procurement": n, "logistics": n},
  "industries": [...],
  "systems": [...],           // ERP/planning/analytics tools actually named
  "top_achievements": [3–5 short lines, each with the metric if the resume has one],
  "seniority": "ic" | "senior_ic" | "manager" | "senior_manager" | "director",
  "education": "...",
  "certifications": [...]
}

Resume:
{{base_resume}}
