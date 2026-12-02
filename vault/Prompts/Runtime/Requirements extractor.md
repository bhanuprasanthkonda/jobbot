---
version: 1
tier: [local, haiku]
schema: PostingExtract
---
> **Sent by:** `jobbot/score.py` step 1, every filtered posting
> **Model (local_only):** Qwen3.6-35B-A3B (thinking OFF)
> **Model (cloud profile):** Gemini Flash-Lite / GPT nano
> **Never paste this manually** — the router loads it. Bump `version:` above after editing.

Extract structured facts from a job posting. JSON only. Do not add anything not in the text. Unknown → null.

Schema:
{
  "function": "planning" | "procurement" | "logistics" | "other",
  "seniority": "ic" | "senior_ic" | "manager" | "senior_manager" | "director_plus",
  "salary_min": number|null, "salary_max": number|null,
  "remote": "remote" | "hybrid" | "onsite" | "unknown",
  "location_us": true|false|null,
  "must_have": [max 8 short requirement strings],
  "nice_to_have": [max 5],
  "systems": [named tools/ERPs],
  "years_required": number|null,
  "clearance_required": true|false,
  "contract": true|false,
  "staffing_agency": true|false
}

Posting title: {{title}}
Company: {{company}}
Location: {{location}}
Text:
{{posting_text}}
