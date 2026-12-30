#!/usr/bin/env bash
# Backup of everything Jarvis would lose with the server: data/ (web login, API keys, sessions,
# history DB, schedules), memory/ (Jarvis's notes), .env, and Claude's login + conversations
# (the claude-home volume). Camera snapshots and logs are left out.
#
# The archive is encrypted (AES-256, openssl) with the passphrase in $KEYFILE, written to
# $DEST, and only the newest $KEEP are kept. Run by cron nightly (./scripts/jarvis.sh backup on)
# or by hand (./scripts/jarvis.sh backup now).
set -euo pipefail
cd "$(dirname "$0")/.."

DEST="${JARVIS_BACKUP_DIR:-$HOME/jarvis-backups}"
KEEP="${JARVIS_BACKUP_KEEP:-14}"
KEYFILE="${JARVIS_BACKUP_KEYFILE:-$HOME/.config/jarvis/backup.key}"
CONTAINER="${JARVIS_CONTAINER:-jarvis}"
LOG=data/logs/backup.log

log() { mkdir -p data/logs; echo "$(date '+%F %T') $*" | tee -a "$LOG"; }

command -v openssl >/dev/null || { log "FAILED: openssl is not installed"; exit 1; }
[ -s "$KEYFILE" ] || { log "FAILED: no passphrase at $KEYFILE (run: ./scripts/jarvis.sh backup on)"; exit 1; }

umask 077
mkdir -p "$DEST"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
stage="$tmp/jarvis"
mkdir -p "$stage"

# Files from the repo folder (the live DB is copied separately so the copy is consistent).
items=(data memory)
[ -f .env ] && items+=(.env)
tar -C . --exclude=data/logs --exclude=data/uploads --exclude='data/jarvis.db*' \
    --exclude='*.tmp' --exclude='*.lock' -cf - "${items[@]}" | tar -C "$stage" -xf -

if [ -f data/jarvis.db ]; then
  python3 - data/jarvis.db "$stage/data/jarvis.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()
PY
fi

# Claude's login and conversations live in a Docker volume; read them through the container.
if docker exec "$CONTAINER" true 2>/dev/null; then
  docker exec "$CONTAINER" sh -c 'cd /home/jarvis && tar -cf - --exclude=.claude/shell-snapshots \
      --exclude=.claude/statsig --exclude=.claude/telemetry .claude $(test -f .claude.json && echo .claude.json)' \
      > "$stage/claude-home.tar"
else
  log "WARNING: container '$CONTAINER' is not running - Claude's login and conversations are not in this backup"
fi

out="$DEST/jarvis-$(date +%F-%H%M%S).tar.gz.enc"
tar -C "$tmp" -czf - jarvis | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass "file:$KEYFILE" -out "$out.part"
mv "$out.part" "$out"

# Keep the newest $KEEP.
ls -1t "$DEST"/jarvis-*.tar.gz.enc 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f --
log "OK $(basename "$out") ($(du -h "$out" | cut -f1)); $(ls -1 "$DEST"/jarvis-*.tar.gz.enc | wc -l) kept in $DEST"
