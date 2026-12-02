#!/bin/bash
# One-click job search: double-click in Finder, or run `./search.command` in a terminal.
# doctor -> (LinkedIn/Indeed login if switched on) -> schedule install -> jobbot run -> digest path.
# Every step is idempotent and safe to re-run. The dashboard is a separate double-click:
# dashboard.command.
set -uo pipefail

pause_and_exit() {
    read -n 1 -s -r -p "Press any key to close..."
    echo
    exit "${1:-1}"
}

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! cd "$REPO"; then
    echo "Can't cd to $REPO"
    pause_and_exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
    echo "uv is not installed or not on PATH (https://docs.astral.sh/uv/). Install it and try again."
    pause_and_exit 1
fi

PROFILE="${JOBBOT_PROFILE:-$(sed -nE 's/^default_profile:[[:space:]]*"?([^"#[:space:]]+)"?.*/\1/p' config/settings.yaml)}"
PROFILE="${PROFILE:-example}"
DATA_DIR="$REPO/profiles/$PROFILE/data"
mkdir -p "$DATA_DIR"
JOBBOT=(uv run jobbot --profile "$PROFILE")

echo "== jobbot doctor =="
"${JOBBOT[@]}" doctor || echo "(doctor reported problems above - continuing anyway)"

echo
echo "== LinkedIn/Indeed login =="
# S8: only when a browser source is switched on (settings.yaml `sources:` / criteria.yaml override).
# `jobbot sources status` prints one "name on|off" line per source.
BROWSER_ON="$("${JOBBOT[@]}" sources status 2>/dev/null | awk '$1=="linkedin"||$1=="indeed"{if($2=="on")print $1}' | tr '\n' ' ')"
LOGIN_STAMP="$DATA_DIR/.logged_in"
if [ -z "$BROWSER_ON" ]; then
    echo "linkedin/indeed are off (jobbot sources enable linkedin to turn one on) - skipping"
elif [ -f "$LOGIN_STAMP" ]; then
    echo "already logged in (found $LOGIN_STAMP) - skipping"
else
    LOGIN_OK=1
    for SRC in $BROWSER_ON; do
        "${JOBBOT[@]}" browser login --source "$SRC" || LOGIN_OK=0
    done
    if [ "$LOGIN_OK" -eq 1 ]; then
        touch "$LOGIN_STAMP"
    else
        echo "LinkedIn/Indeed login did not complete - will retry next run"
    fi
fi

echo
echo "== schedule =="
"${JOBBOT[@]}" schedule install
"${JOBBOT[@]}" schedule status

echo
echo "== jobbot run =="
RUN_LOG="$(mktemp)"
"${JOBBOT[@]}" run 2>&1 | tee "$RUN_LOG"
RUN_STATUS=${PIPESTATUS[0]}
if [ "$RUN_STATUS" -ne 0 ]; then
    echo "jobbot run failed - paste the error into Claude Code"
    rm -f "$RUN_LOG"
    pause_and_exit 1
fi

echo
grep '^digest:' "$RUN_LOG" || echo "digest: see $DATA_DIR for today's file"
echo "(stable link: vault -> Jobs/$PROFILE/_latest.md; dashboard: double-click dashboard.command)"
rm -f "$RUN_LOG"
pause_and_exit 0
