#!/usr/bin/env bash
# Wrapper for byui_surplus_watch.py — appends each run's report to a log file.
# Use this in your scheduler (cron / Task Scheduler) so you keep a history.
#
#   ./byui_surplus_run.sh
#
# Env vars (optional):
#   SURPLUS_HOME   directory holding the scripts (default: script's own dir)
#   SURPLUS_LOG    log file (default: $SURPLUS_HOME/surplus_changes.log)

set -euo pipefail

SURPLUS_HOME="${SURPLUS_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
SURPLUS_LOG="${SURPLUS_LOG:-$SURPLUS_HOME/surplus_changes.log}"

# Pick a python that has requests + bs4.
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python

echo "=== $(date -u '+%Y-%m-%d %H:%M:%S UTC') ===" >> "$SURPLUS_LOG"
# --quiet: only write output when something changed; --json archives each snapshot.
"$PY" "$SURPLUS_HOME/byui_surplus_watch.py" \
    --state "$SURPLUS_HOME/surplus_state.json" \
    --json  "$SURPLUS_HOME/surplus_latest.json" \
    --quiet >> "$SURPLUS_LOG" 2>&1 || echo "  (run failed — see above)" >> "$SURPLUS_LOG"
echo >> "$SURPLUS_LOG"
