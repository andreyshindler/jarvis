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
#   ./scripts/jarvis.sh telegram    connect a Telegram bot so reminders also reach your phone
#   ./scripts/jarvis.sh backup now|on|off|status|key|restore FILE   encrypted nightly backup
set -euo pipefail
cd "$(dirname "$0")/.."

C=jarvis
dc() { docker compose "$@"; }
in_c() { docker exec -it "$C" "$@"; }

prepare_dirs() {
  # Create bind-mount dirs as the current user so the container (same uid) can write them.
  mkdir -p data/uploads data/logs memory/journal brain brain-inbox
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
    python3 - <<'PY' || true
import json, time
try:
    u = json.load(open('data/tts-usage.json'))
    if u.get('month') == time.strftime('%Y-%m', time.gmtime()):
        print(f"--- azure voice this month: {u.get('azure_chars', 0):,} of 500,000 free characters")
except FileNotFoundError:
    pass
try:
    n = len(json.load(open('data/schedules.json')).get('items', []))
    print(f'--- scheduled reminders/tasks: {n}')
except FileNotFoundError:
    pass
PY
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
  telegram)
    # Bot token at a hidden prompt; the chat id is found from the message you send the bot.
    prepare_dirs
    python3 - data/apikeys.json <<'PY'
import getpass, json, os, re, sys, urllib.request
path = sys.argv[1]
keys = json.load(open(path)) if os.path.exists(path) else {}
print('1. In Telegram, talk to @BotFather, send /newbot and follow the steps.')
print('2. Paste the bot token it gives you here.')
token = getpass.getpass('Bot token (input hidden): ').strip()
if not re.fullmatch(r'\d{5,15}:[A-Za-z0-9_-]{30,64}', token):
    sys.exit('Nothing saved: that does not look like a bot token.')
api = f'https://api.telegram.org/bot{token}'
def call(method, **params):
    data = json.dumps(params).encode() if params else None
    req = urllib.request.Request(f'{api}/{method}', data=data, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)
try:
    me = call('getMe')['result']
except Exception:
    sys.exit('Nothing saved: Telegram did not accept the token.')
print(f'3. Open https://t.me/{me["username"]} , press Start (or send any message), then press Enter here.')
with open('/dev/tty') as tty:
    tty.readline()
chats = [u['message']['chat'] for u in call('getUpdates').get('result', []) if 'message' in u]
if not chats and keys.get('telegram_bot_token') == token and keys.get('telegram_chat_id'):
    # Jarvis is already talking to this bot and may have picked the message up first.
    chats = [{'id': int(keys['telegram_chat_id'])}]
if not chats:
    sys.exit('Nothing saved: no message reached the bot yet. Send it a message and run this again.')
chat = chats[-1]
keys['telegram_bot_token'], keys['telegram_chat_id'] = token, str(chat['id'])
tmp = path + '.tmp'
with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
    json.dump(keys, f, indent=2)
os.replace(tmp, path)
call('sendMessage', chat_id=chat['id'], text='JARVIS is connected. Write to me or send a voice message; reminders will arrive here too.')
print(f'Saved (chat with {chat.get("first_name") or chat.get("title") or chat["id"]}). A test message was sent.')
PY
    ;;
  brain)
    # Read-only access to the Second Brain wiki: brain [/path/to/second-brain | off | write on|off | share [user]]
    prepare_dirs
    me=$(whoami)
    target="${2:-/home/brain/second-brain}"
    if [ "$target" = write ]; then
      case "${3:-}" in
        on)  v=1; msg="Jarvis may now hand items to the Second Brain (brain-inbox/); the wiki itself stays read-only." ;;
        off) v=0; msg="Jarvis can only read the Second Brain again." ;;
        *)   echo "Usage: $0 brain write on|off  (now: $(grep -q '^JARVIS_BRAIN_WRITE=1' .env && echo on || echo off))"; exit 1 ;;
      esac
      sed -i '/^JARVIS_BRAIN_WRITE=/d' .env
      echo "JARVIS_BRAIN_WRITE=$v" >> .env
      dc up -d
      echo "$msg Send /new to Jarvis so he picks it up."
      exit 0
    fi
    if [ "$target" = share ]; then
      u="${3:-brain}"
      echo "Let user '$u' (the Second Brain) READ Jarvis's journal and inbox (run once, needs sudo):"
      echo "  sudo setfacl -m u:$u:x $HOME $PWD $PWD/memory"
      echo "  sudo setfacl -R -m u:$u:rX $PWD/memory/journal $PWD/brain-inbox"
      echo "  sudo setfacl -R -d -m u:$u:rX $PWD/memory/journal $PWD/brain-inbox"
      echo "Then in the Second Brain: echo $PWD > ~/.config/second-brain/jarvis_dir (as $u)"
      exit 0
    fi
    if [ "$target" = off ]; then
      sed -i '/^JARVIS_BRAIN_WIKI=/d' .env
      dc up -d
      echo "Second Brain disconnected."
      exit 0
    fi
    wiki="${target%/}"
    [ -f "$wiki/index.md" ] 2>/dev/null || wiki="$wiki/wiki"
    if [ ! -r "$wiki/index.md" ] || [ -n "$(find "$wiki" ! -readable -print -quit 2>/dev/null)" ]; then
      echo "Can't read all of $wiki as $me."
      echo "Give $me read-only access once (needs sudo; 'sudo apt-get install -y acl' if setfacl is missing):"
      parents=""; d=$(dirname "$wiki")
      while [ "$d" != "/" ] && [ "$d" != "/home" ]; do parents="$d $parents"; d=$(dirname "$d"); done
      echo "  sudo setfacl -m u:$me:x $parents"
      echo "  sudo setfacl -R -m u:$me:rX $wiki"
      echo "  sudo setfacl -R -d -m u:$me:rX $wiki"
      echo "Then run this again."
      exit 1
    fi
    sed -i '/^JARVIS_BRAIN_WIKI=/d' .env
    echo "JARVIS_BRAIN_WIKI=$wiki" >> .env
    dc up -d
    sleep 3
    echo "Connected read-only: $wiki"
    docker exec "$C" python3 /agent/tools/brain.py list | head -1
    docker exec "$C" sh -c 'touch /agent/brain/.write-test 2>/dev/null && rm -f /agent/brain/.write-test && echo "!! WARNING: the wiki is writable from Jarvis" || echo "Jarvis cannot write there (read-only mount)."'
    ;;
  backup)
    KEYFILE="${JARVIS_BACKUP_KEYFILE:-$HOME/.config/jarvis/backup.key}"
    DEST="${JARVIS_BACKUP_DIR:-$HOME/jarvis-backups}"
    CRON_LINE="17 3 * * * $PWD/scripts/backup.sh >/dev/null 2>&1"
    current() { crontab -l 2>/dev/null | grep -v 'scripts/backup.sh' || true; }
    new_key() {
      [ -s "$KEYFILE" ] && return 0
      mkdir -p "$(dirname "$KEYFILE")"; chmod 700 "$(dirname "$KEYFILE")"
      (umask 077; openssl rand -base64 32 | tr -d '\n' > "$KEYFILE")
      echo "Created a backup passphrase. Save it in your password manager - without it the backups can't be opened:"
      echo; echo "    $(cat "$KEYFILE")"; echo
    }
    case "${2:-status}" in
      now) new_key; chmod +x scripts/backup.sh; scripts/backup.sh ;;
      on)
        new_key; chmod +x scripts/backup.sh
        { current; echo "$CRON_LINE"; } | crontab -
        echo "Nightly backup ON (03:17), into $DEST, newest 14 kept. Log: $PWD/data/logs/backup.log"
        echo "Making the first one now..."; scripts/backup.sh
        ;;
      off) current | crontab -; echo "Nightly backup OFF (existing backups are kept)." ;;
      key) [ -s "$KEYFILE" ] && cat "$KEYFILE" && echo || echo "No passphrase yet (run: $0 backup on)" ;;
      restore)
        f="${3:?usage: $0 backup restore FILE}"
        out="$HOME/jarvis-restore-$(date +%F-%H%M)"; mkdir -p "$out"
        openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass "file:$KEYFILE" -in "$f" | tar -C "$out" -xzf -
        echo "Opened into $out/jarvis (live data was NOT changed). To put it back:"
        echo "  $0 down"
        echo "  cp -a $out/jarvis/data $out/jarvis/memory . ; [ -f $out/jarvis/.env ] && cp $out/jarvis/.env ."
        echo "  docker run --rm -v jarvis_claude-home:/h -v $out/jarvis:/b alpine tar -C /h -xf /b/claude-home.tar"
        echo "  $0 up"
        ;;
      *)
        if crontab -l 2>/dev/null | grep -q 'scripts/backup.sh'; then echo "Nightly backup: ON (03:17)"; else echo "Nightly backup: OFF"; fi
        echo "--- newest backups in $DEST"
        ls -1th "$DEST"/jarvis-*.tar.gz.enc 2>/dev/null | head -5 | while read -r f; do echo "  $(du -h "$f" | cut -f1)  $(basename "$f")"; done || true
        latest=$(ls -1t "$DEST"/jarvis-*.tar.gz.enc 2>/dev/null | head -1 || true)
        if [ -n "$latest" ]; then
          echo "--- copy the newest to your computer (run there):"
          echo "  scp $(id -un)@$(hostname -f 2>/dev/null || hostname):$latest ."
        fi
        echo "--- last log lines"; tail -n 5 data/logs/backup.log 2>/dev/null || echo "(no backups yet)"
        ;;
    esac
    ;;
  *)       sed -n '2,17p' "$0" ;;
esac
