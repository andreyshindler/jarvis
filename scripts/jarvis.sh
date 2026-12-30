#!/usr/bin/env bash
# Host-side helper for the Jarvis container. Run from the repo root on the VPS.
#
#   ./scripts/jarvis.sh up          build + start (or restart with new code)
#   ./scripts/jarvis.sh down        stop
#   ./scripts/jarvis.sh attach      open the tmux session (detach: Ctrl-b d)
#   ./scripts/jarvis.sh login       log Claude Code in with your Claude subscription (one time)
#   ./scripts/jarvis.sh passwd      set the web login username/password
#   ./scripts/jarvis.sh logs        follow container logs
#   ./scripts/jarvis.sh status      container + health + Claude login status
#   ./scripts/jarvis.sh shell       bash inside the container
#   ./scripts/jarvis.sh update      git pull + up
#   ./scripts/jarvis.sh new-chat    start a fresh Claude conversation
#   ./scripts/jarvis.sh autoupdate on|off|status   deploy automatically when main changes (cron, every minute)
#   ./scripts/jarvis.sh azure-key   save the Azure Speech key + region into data/apikeys.json (typed, not shown)
set -euo pipefail
cd "$(dirname "$0")/.."

C=jarvis
dc() { docker compose "$@"; }
in_c() { docker exec -it "$C" "$@"; }

prepare_dirs() {
  # Create bind-mount dirs as the current user so the container (same uid) can write them.
  mkdir -p data/uploads data/logs memory
  chmod 700 data
  [ -f data/apikeys.json ] && chmod 600 data/apikeys.json || true
  if [ ! -f .env ] && [ -f .env.example ]; then cp .env.example .env; echo "Created .env from .env.example"; fi
  if ! grep -q '^JARVIS_UID=' .env 2>/dev/null; then
    printf 'JARVIS_UID=%s\nJARVIS_GID=%s\n' "$(id -u)" "$(id -g)" >> .env
  fi
}

case "${1:-help}" in
  up)
    prepare_dirs
    dc up -d --build
    echo "Jarvis is starting. Attach with: $0 attach"
    [ -f data/jarvis-auth.json ] || echo "!! No web login yet — run: $0 passwd"
    ;;
  down)    dc down ;;
  attach)  in_c tmux attach -t jarvis ;;
  login)
    echo "Starting Claude Code inside the container."
    echo "Type /login, choose your Claude subscription, open the link it shows, paste the code back."
    echo "When it says you're logged in, type /exit."
    in_c bash -lc 'cd /agent && claude'
    ;;
  passwd)  in_c python3 /app/set_password.py "${2:-}" ;;
  logs)    dc logs -f --tail=200 ;;
  status)
    dc ps
    echo "--- health"; curl -fsS http://127.0.0.1:18788/health && echo || echo "bridge not responding"
    echo "--- claude"; docker exec "$C" bash -lc 'cd /agent && timeout 60 claude -p "Reply with just: OK" --permission-mode dontAsk 2>&1 | tail -3' || true
    ;;
  shell)   in_c bash ;;
  update)  git pull --ff-only && "$0" up ;;
  new-chat) docker exec "$C" rm -f /data/claude-session.json && echo "Next message starts a new conversation." ;;
  autoupdate)
    CRON_LINE="* * * * * $PWD/scripts/auto-update.sh"
    current() { crontab -l 2>/dev/null | grep -v 'scripts/auto-update.sh' || true; }
    case "${2:-status}" in
      on)
        chmod +x scripts/auto-update.sh
        { current; echo "$CRON_LINE"; } | crontab -
        echo "Auto-update ON: the server checks GitHub every minute and deploys new commits on main."
        echo "Log: $PWD/data/logs/auto-update.log"
        ;;
      off)
        current | crontab -
        echo "Auto-update OFF."
        ;;
      *)
        if crontab -l 2>/dev/null | grep -q 'scripts/auto-update.sh'; then echo "Auto-update: ON"; else echo "Auto-update: OFF"; fi
        echo "--- last log lines"; tail -n 8 data/logs/auto-update.log 2>/dev/null || echo "(no runs logged yet)"
        ;;
    esac
    ;;
  azure-key)
    # The key is typed at a hidden prompt and written straight into data/apikeys.json (mode 600).
    # The bridge reads that file on every request, so no restart is needed.
    prepare_dirs
    python3 - data/apikeys.json <<'PY'
import getpass, json, os, re, sys
path = sys.argv[1]
keys = json.load(open(path)) if os.path.exists(path) else {}
key = getpass.getpass('Azure Speech KEY 1 (input hidden): ').strip()
with open('/dev/tty') as tty:
    print('Region / Location, e.g. westeurope: ', end='', flush=True)
    region = tty.readline().strip().lower().replace(' ', '')
if not key or not re.fullmatch(r'[a-z0-9]{2,40}', region):
    sys.exit('Nothing saved: empty key or bad region.')
keys['azure_speech_key'], keys['azure_speech_region'] = key, region
tmp = path + '.tmp'
with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
    json.dump(keys, f, indent=2)
os.replace(tmp, path)
print(f'Saved (key ending ...{key[-4:]}, region {region}). Jarvis uses Azure from the next reply.')
PY
    ;;
  *)       sed -n '2,17p' "$0" ;;
esac
