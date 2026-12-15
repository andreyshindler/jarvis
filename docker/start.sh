#!/usr/bin/env bash
# Container entrypoint: builds the "jarvis" tmux session and keeps the container alive
# for as long as that session exists.
#
#   window 0 "bridge" — the web bridge (auto-restarts if it crashes)
#   window 1 "chat"   — live transcript of the web conversation (tool calls included)
#   window 2 "claude" — shell in the agent workspace; run `jarvis-claude` to open the
#                       same Claude conversation interactively
#
# Attach from the host:  ./scripts/jarvis.sh attach   (detach again with Ctrl-b d)
set -euo pipefail

SESSION=jarvis
mkdir -p /data/logs /data/uploads
touch /data/logs/chat.log
export PYTHONUNBUFFERED=1

tmux kill-session -t "$SESSION" 2>/dev/null || true
tmux new-session -d -s "$SESSION" -n bridge -c /app \
  "while true; do python3 /app/jarvis_proxy.py 2>&1 | tee -a /data/logs/bridge.log; echo '!! bridge exited — restarting in 2s'; sleep 2; done"
tmux new-window -t "$SESSION:1" -n chat -c /data/logs "tail -n 100 -F /data/logs/chat.log"
tmux new-window -t "$SESSION:2" -n claude -c /agent
tmux send-keys -t "$SESSION:2" "clear; echo 'Jarvis agent workspace. Run: jarvis-claude   (opens the same conversation as the web chat)'" Enter
tmux select-window -t "$SESSION:0"

# Keep the container in the foreground while the tmux server is alive.
while tmux has-session -t "$SESSION" 2>/dev/null; do sleep 5; done
echo "tmux session ended — container exiting"
