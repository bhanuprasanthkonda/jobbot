"""Ashby quirks: hosted application page (jobs.ashbyhq.com/<slug>/<id>/application, client-rendered;
yes/no questions are button pairs with data-option)."""

from __future__ import annotations

FORM_URL = "https://jobs.ashbyhq.com/{slug}/{id}/application"
SUBMIT = "button.ashby-application-form-submit-button"
# quirk: a second, unlabelled "autofill from resume" file input precedes the real one
STANDARD = {"id:_systemfield_resume": "resume"}


def options(html: str) -> dict[str, list[str]]:
    return {}  # rendered DOM carries the options
