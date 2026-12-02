"""macOS notification via osascript. Shared by `jobbot run` (end-of-run summary), the
browser anti-ban guard (jobbot/discover/browser.py — captcha/429/unusual-activity/login
redirect) and the apply bot's hand-off (jobbot/apply/handoff.py)."""

from __future__ import annotations

import subprocess

# Title and message travel as argv, never inside the script text: a company name scraped from a
# job board can't break out of an AppleScript string literal (`"` / `\` / `do shell script`).
SCRIPT = ["-e", "on run argv"]
SCRIPT += ["-e", "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run"]


def notify(title: str, message: str) -> bool:
    """Returns False (never raises) if it couldn't be sent — e.g. no display session, or
    launchd's minimal environment doesn't have `osascript` resolvable."""
    try:
        subprocess.run(["osascript", *SCRIPT, title, message], check=False, timeout=5)
        return True
    except (OSError, subprocess.SubprocessError):
        return False
