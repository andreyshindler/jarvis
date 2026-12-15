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
  *)       sed -n '2,15p' "$0" ;;
esac
