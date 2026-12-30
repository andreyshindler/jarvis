#!/usr/bin/env bash
# Auto-deploy: if origin/main has new commits, pull them and rebuild/restart the container.
# Runs from cron every minute (install with: ./scripts/jarvis.sh autoupdate on).
# Pull-based on purpose: no inbound port, no SSH key stored in GitHub.
# Log: data/logs/auto-update.log
set -uo pipefail
cd "$(dirname "$0")/.."
export PATH="$PATH:/usr/local/bin:/usr/bin:/bin"

LOG=data/logs/auto-update.log
FAILED=data/logs/.auto-update-failed
mkdir -p data/logs

# One run at a time (a build can take longer than a minute).
exec 9>/tmp/jarvis-auto-update.lock
flock -n 9 || exit 0

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }

if ! git fetch -q origin main 2>>"$LOG"; then
  log "git fetch failed (network?) — will retry next minute"
  exit 0
fi
LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse origin/main)
[ "$LOCAL" = "$REMOTE" ] && exit 0

# Don't retry the same broken commit every minute; a new push will be tried again.
if [ -f "$FAILED" ] && [ "$(cat "$FAILED")" = "$REMOTE" ]; then exit 0; fi

log "new commit on main: $(git log --oneline -1 "$REMOTE") — updating"
if ! git merge --ff-only -q origin/main >>"$LOG" 2>&1; then
  log "FAILED: local checkout can't fast-forward (local changes?). Fix by hand, then push again."
  echo "$REMOTE" > "$FAILED"
  exit 1
fi
mkdir -p brain brain-inbox memory/journal   # empty stand-in for the Second Brain mount until jarvis.sh brain sets one
if docker compose up -d --build >>"$LOG" 2>&1; then
  rm -f "$FAILED"
  log "OK: running $(git log --oneline -1)"
else
  log "FAILED: docker compose build/up failed for $(git log --oneline -1). Previous container may still be running."
  echo "$REMOTE" > "$FAILED"
  exit 1
fi
