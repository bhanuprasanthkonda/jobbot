#!/bin/bash
# One-click dashboard: double-click in Finder, or run `./dashboard.command` in a terminal.
# Starts `jobbot serve` (every profile, http://127.0.0.1:<port>/) if it isn't already up, then
# opens it in the browser. Idempotent. Runs with --reload: edits under jobbot/ restart it. The job search itself is search.command.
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
PORT="$(sed -nE 's/^port:[[:space:]]*([0-9]+).*/\1/p' config/settings.yaml)"
PORT="${PORT:-8787}"
# `share: true` in settings.yaml -> bind for Tailscale too (needs dashboard_password)
# Plain string, not an array: bash 3.2 (macOS's stock /bin/bash) treats an empty
# array expansion as unbound under `set -u`; a possibly-empty string is fine.
SHARE_FLAG=""
grep -qE '^share:[[:space:]]*true' config/settings.yaml && SHARE_FLAG="--share"

echo "== dashboard =="
if curl -s -o /dev/null "http://127.0.0.1:$PORT/"; then
    echo "already running on port $PORT"
else
    nohup uv run jobbot --profile "$PROFILE" serve --reload $SHARE_FLAG > "$DATA_DIR/serve.log" 2>&1 &
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        sleep 1
        curl -s -o /dev/null "http://127.0.0.1:$PORT/" && break
    done
    if ! curl -s -o /dev/null "http://127.0.0.1:$PORT/"; then
        echo "dashboard did not come up - see $DATA_DIR/serve.log"
        pause_and_exit 1
    fi
    echo "started on port $PORT (log: $DATA_DIR/serve.log)"
fi
open "http://127.0.0.1:$PORT/"
echo "stop it later with: pkill -f 'jobbot.*serve'"
pause_and_exit 0
