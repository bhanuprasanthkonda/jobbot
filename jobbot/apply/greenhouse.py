"""Greenhouse quirks: the hosted form (job-boards.greenhouse.io, server-rendered Remix, so
company-site embeds are bypassed), its Submit button, the resume input, and dropdown options
(react-select comboboxes, options only in the page's `window.__remixContext` JSON). Field
understanding itself is the generic engine's job (forms + driver)."""

from __future__ import annotations

import json

FORM_URL = "https://job-boards.greenhouse.io/{slug}/jobs/{id}"
SUBMIT = ".application--submit button[type=submit]"
# quirk: the file inputs are labelled "Attach" - say which one is the resume
STANDARD = {"id:resume": "resume", "id:cover_letter": "cover_letter"}


def options(html: str) -> dict[str, list[str]]:
    """{field name: option labels} for every select-type question in the Remix loader data."""
    marker = "window.__remixContext ="
    i = html.find(marker)
    if i == -1:
        return {}
    try:
        data, _ = json.JSONDecoder().raw_decode(html[i + len(marker) :].lstrip())
    except ValueError:
        return {}
    out: dict[str, list[str]] = {}

    def walk(o: object) -> None:
        if isinstance(o, dict):
            vals = o.get("values")
            if isinstance(o.get("name"), str) and isinstance(vals, list):
                out[o["name"]] = [str(v.get("label")) for v in vals if isinstance(v, dict)]
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return out
