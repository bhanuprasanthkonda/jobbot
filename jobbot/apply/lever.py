"""Lever quirks: hosted apply page (jobs.lever.co/<slug>/<id>/apply, plain server-rendered form)."""

from __future__ import annotations

FORM_URL = "https://jobs.lever.co/{slug}/{id}/apply"
SUBMIT = "#btn-submit"
# quirk: the resume input sits in a <label> full of upload-status text
STANDARD = {"name:resume": "resume"}


def options(html: str) -> dict[str, list[str]]:
    return {}  # native <select>/radios: options are in the DOM
