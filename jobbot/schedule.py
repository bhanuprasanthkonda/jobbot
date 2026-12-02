"""launchd scheduling for `jobbot run --all` (S4; every profile, one job, 2026-09-16).
Plist rendering is pure (testable without touching the real LaunchAgents dir or `launchctl`);
`install`/`uninstall`/`status` are thin subprocess wrappers the CLI calls."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

LABEL = "com.jobbot.agent"
LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
PLIST_PATH = LAUNCH_AGENTS_DIR / f"{LABEL}.plist"
HOURS = [9, 13, 16]  # three runs a day; a run missed while the Mac was asleep fires at the next wake


def schedule_hours() -> list[int]:
    """Wall-clock hours of the daily `StartCalendarInterval` entries (launchd fires once per entry)."""
    return list(HOURS)


def render_plist(*, uv_path: str, repo: Path, logs_dir: Path, label: str = LABEL) -> str:
    calendar = "".join(
        f"<dict><key>Hour</key><integer>{h}</integer><key>Minute</key><integer>0</integer></dict>"
        for h in schedule_hours()
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{label}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{uv_path}</string>
        <string>run</string>
        <string>--project</string>
        <string>{repo}</string>
        <string>jobbot</string>
        <string>run</string>
        <string>--all</string>
    </array>
    <key>StartCalendarInterval</key>
    <array>{calendar}</array>
    <key>StandardOutPath</key><string>{logs_dir / "jobbot.out.log"}</string>
    <key>StandardErrorPath</key><string>{logs_dir / "jobbot.err.log"}</string>
    <key>RunAtLoad</key><false/>
</dict>
</plist>
"""


def _uid() -> str:
    return subprocess.run(["id", "-u"], capture_output=True, text=True, check=True).stdout.strip()


def install(repo: Path, logs_dir: Path) -> Path:
    uv_path = shutil.which("uv")
    if not uv_path:
        raise RuntimeError("uv not found on PATH — install it, or edit the plist by hand after this")
    logs_dir.mkdir(parents=True, exist_ok=True)
    LAUNCH_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_text(render_plist(uv_path=uv_path, repo=repo, logs_dir=logs_dir))
    # bootout first: bootstrap of an already-loaded label is a silent no-op, so a reinstall
    # (new hours, new arguments) would otherwise keep running the old definition until reboot.
    subprocess.run(["launchctl", "bootout", f"gui/{_uid()}/{LABEL}"], check=False, capture_output=True)
    subprocess.run(["launchctl", "bootstrap", f"gui/{_uid()}", str(PLIST_PATH)], check=False)
    return PLIST_PATH


def uninstall() -> bool:
    if not PLIST_PATH.exists():
        return False
    subprocess.run(["launchctl", "bootout", f"gui/{_uid()}/{LABEL}"], check=False)
    PLIST_PATH.unlink()
    return True


def status() -> str:
    if not PLIST_PATH.exists():
        return "not installed"
    result = subprocess.run(["launchctl", "list", LABEL], capture_output=True, text=True, check=False)
    return "loaded" if result.returncode == 0 else "plist present but not loaded"
