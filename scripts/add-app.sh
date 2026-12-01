#!/bin/bash
# Create a Redis instance for an app from the terminal (the console does the same:
# Instances > New instance). Prints the REDIS_URL for the app, password included, once.
#
#   ./scripts/add-app.sh <name> <cache|queue|session> [memory_mb] [--tailscale]
#
# Examples:
#   ./scripts/add-app.sh getride queue
#   ./scripts/add-app.sh getride-cache cache 512
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
[ $# -ge 2 ] || { sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
PY="$REPO/.venv/bin/python"
[ -x "$PY" ] || { echo "No $PY: set up the virtualenv first (README, Quick start)."; exit 1; }

name="$1"; kind="$2"; shift 2
args=(add "$name" "$kind")
for a in "$@"; do
  case "$a" in
    --tailscale) args+=(--tailscale) ;;
    ''|*[!0-9]*) echo "unknown argument: $a"; exit 2 ;;
    *) args+=(--memory "$a") ;;
  esac
done
cd "$REPO" && exec "$PY" -m app.cli "${args[@]}"
