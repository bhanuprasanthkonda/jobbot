---
version: 3
tier: [local_long, haiku]
schema: FieldMapping
---
> **Sent by:** `jobbot/apply/driver.py` (`_map_batch`) for form fields the code couldn't map (label dictionary, screening answers)
> **Model (local_only):** Qwen3.6-35B-A3B on the `local_long` tier (4000 max tokens), thinking OFF
> **Model (cloud profile):** Flash-Lite → Haiku 4.5
> **v2 (P3a):** one batched call per form for every field the code couldn't map; per-field confidence (< 0.6 → treated as unanswered).
> **v3 (2026-10-06):** compact reply — fields by `id`, options by number, no labels/option text/reasons echoed (the v2 reply for 20 Asana fields was cut off at 800 tokens). At most 8 fields per call; a reply that doesn't parse is retried as two half-size calls. Consent / certification / agreement questions never reach this prompt (the human answers them).
> **Never paste this manually** — the router loads it. Bump `version:` above after editing.

Map each job-application form field below to the candidate's data. JSON only, no prose.

Return {"fields": [...]} with exactly one entry per field, in the order given, each referencing the field by its `id`:
- `{"id": 1, "action": "fill", "value": "...", "confidence": 0.9}` — field WITHOUT `options` (a text box, or a dropdown whose options aren't listed — then `value` is the answer text the candidate would pick, e.g. "No"): `value` copied character for character from the profile or prepared answers.
- `{"id": 2, "action": "select", "option": 3, "confidence": 0.9}` — only for a field WITH numbered `options`: `option` is the number of the option that is the candidate's answer.
- `{"id": 3, "action": "skip", "confidence": 0.9}` — no matching data.
- `{"id": 4, "action": "needs_human", "confidence": 0.9}` — required, and no matching data; or it asks for ID numbers, a background check, an assessment, or accepting terms.

Never repeat a field's label or an option's text in the reply. No other keys.

Prepared answers are question → answer pairs. One counts for a field asking the same thing in other words ("Have you worked for Acme before?" answers "Have you been employed or engaged by an Acme entity?"). A field without options that the prepared answers / profile answer gets that answer's text verbatim (e.g. "Current Company" → the current company line).

`confidence` is how sure you are the value is exactly what the candidate would answer, from the data given (not how plausible it sounds).

Never invent values. Never choose an option "closest to" the truth for eligibility questions — if unsure, needs_human. Optional fields with no matching data: skip.

Fields:
{{fields_json}}

Profile:
{{profile_md}}

Prepared answers:
{{answers_json}}
