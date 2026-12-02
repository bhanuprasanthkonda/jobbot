"""Experimental "Try with bot" on any other careers site (not Workday, never LinkedIn/Indeed):
the same generic engine, no site quirks. The form may sit in an iframe (the driver extracts
from every frame) or behind an "Apply" button (the driver clicks it once)."""

from __future__ import annotations

SUBMIT = "button[type=submit], input[type=submit]"
STANDARD: dict[str, str] = {}


def options(html: str) -> dict[str, list[str]]:
    return {}
