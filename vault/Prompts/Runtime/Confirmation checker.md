---
version: 1
tier: [haiku]
schema: ConfirmationResult
---
> **Sent by:** `jobbot/apply/base.py` right after the Submit click
> **Model (local_only):** Qwen3.6-35B-A3B (thinking OFF)
> **Model (cloud profile):** Flash-Lite / Haiku 4.5
> **Never paste this manually** — the router loads it. Bump `version:` above after editing.

Given the text of a web page seen right after clicking Submit on a job application, decide whether the application was successfully submitted.

Return JSON: {"submitted": true|false|"unclear", "evidence": "≤20 words quoted from the page", "next_step": "none" | "email_verification" | "assessment" | "error"}

Page text:
{{page_text}}
