# JARVIS

A personal voice/text assistant in the browser (Hebrew + English, free Edge neural voices with optional ElevenLabs, camera
snapshots, Tuya smart home, usage history). Its brain is **Claude Code** running headless
in a Docker container, with **tmux** inside so you can watch it live and jump into the same
conversation from a terminal.

```
browser ──HTTPS──> nginx ──> 127.0.0.1:18788  [ container "jarvis" ]
                                                  tmux: bridge | chat | claude
                                                  bridge ──> claude -p --resume … (cwd /agent)
```

Claude can only use what [`agent/permissions.json`](agent/permissions.json) allows: web
search/fetch, the Tuya script, and its own `memory/` notes. No other shell commands, no
access to `/data` (your keys and login), and it is confined to the container.

## First-time setup on the VPS (migrating from the OpenClaw proxy)

Run as `komodo` on `srv1515969.hstgr.cloud`.

**1. Docker.** Check `docker compose version`. If missing, install Docker Engine + compose
plugin and add yourself to the `docker` group: `sudo usermod -aG docker komodo`, then log out and in.

**2. Get the code.**

```bash
git clone https://github.com/andreyshindler/jarvis.git ~/jarvis
cd ~/jarvis
```

**3. Bring your existing data over** (same password, same API keys, same history):

```bash
mkdir -p data
cp ~/projects/jarvis/apikeys.json data/
cp ~/.openclaw/jarvis-auth.json data/
cp ~/projects/jarvis/jarvis.db data/ 2>/dev/null || true
chmod 600 data/apikeys.json data/jarvis-auth.json
```

**4. Stop the old proxy** (it uses the same port 18788). OpenClaw itself keeps running, so Telegram is unaffected.

```bash
sudo systemctl disable --now jarvis-proxy
```

**5. Start Jarvis.**

```bash
./scripts/jarvis.sh up
```

**6. Log Claude Code in with your Claude subscription** (one time; stored in a Docker volume):

```bash
./scripts/jarvis.sh login
```

Type `/login`, pick the Claude subscription option, open the link on any device, paste the
code back, then `/exit`. Alternatively run `claude setup-token` on a machine where you're
logged in and put the token in `.env` as `CLAUDE_CODE_OAUTH_TOKEN=…`, then `./scripts/jarvis.sh up`.

**7. nginx.** In `/etc/nginx/sites-enabled/strava-bot`, back up the file, replace the old
JARVIS `location` blocks with the ones in [`nginx-jarvis.conf`](nginx-jarvis.conf), then:

```bash
sudo nginx -t && sudo systemctl reload nginx
```

**8. Check.** `./scripts/jarvis.sh status`, then open `https://srv1515969.hstgr.cloud/jarvis`
and say hello. Optionally set a new, stronger password: `./scripts/jarvis.sh passwd`.

**Rollback:** `./scripts/jarvis.sh down`, `sudo systemctl enable --now jarvis-proxy`, restore
the nginx backup, reload nginx.

## Everyday use

| Command (on the VPS, in `~/jarvis`) | What it does |
|---|---|
| `./scripts/jarvis.sh attach` | Open tmux: window 0 bridge log, 1 live chat transcript, 2 shell. `Ctrl-b 0/1/2` to switch, `Ctrl-b d` to detach |
| `jarvis-claude` (in tmux window 2) | Continue the web conversation in the terminal |
| `./scripts/jarvis.sh autoupdate on` | Deploy automatically: every minute the server checks GitHub and rebuilds when `main` has new commits. `autoupdate status` shows the last runs, `autoupdate off` stops it |
| `./scripts/jarvis.sh update` | Manual `git pull` + rebuild + restart |
| `./scripts/jarvis.sh brain [path\|off]` | Let Jarvis **read** your Second Brain wiki (default `/home/brain/second-brain`), mounted read-only so he can't change it; prints the one-time `setfacl` commands if your user can't read it yet |
| `./scripts/jarvis.sh brain write on\|off` | Allow (or stop) Jarvis handing items to the Second Brain through `brain-inbox/`; the Second Brain files them itself. Off by default |
| `./scripts/jarvis.sh brain share [user]` | Print the `setfacl` commands that let the Second Brain's user read Jarvis's nightly journal (`memory/journal/`) and `brain-inbox/` |
| `./scripts/jarvis.sh telegram` | Connect a Telegram bot (token typed hidden, chat found automatically): talk to Jarvis there by text, voice message (transcribed with Azure Speech) or photo; reminders and warnings arrive there too |
| `./scripts/jarvis.sh backup on` | Nightly encrypted backup of logins, keys, history, notes and Claude's conversations into `~/jarvis-backups` (14 kept). Shows a passphrase once: save it. `backup now / status / restore FILE / off` |
| `./scripts/jarvis.sh azure-key` | Save the Azure Speech key and region (hidden input) into `data/apikeys.json`. Jarvis then speaks with Azure (official, fast) instead of the free Edge service |
| `./scripts/jarvis.sh new-chat` | Next message starts a fresh conversation (or say "/new" in the chat) |
| `./scripts/jarvis.sh logs` / `status` / `shell` / `passwd` | The obvious |

From your PC: `ssh -t komodo@srv1515969.hstgr.cloud 'cd ~/jarvis && ./scripts/jarvis.sh attach'`.

## Configuration

- `.env` (created from [`.env.example`](.env.example) on first `up`): model, timeouts, session lifetime, upload retention, optional OAuth token.
- `data/apikeys.json`: `elevenlabs`, `elevenlabs_voice`, `tuya_client_id`, `tuya_client_secret`, `tuya_uid`, `tuya_region`.
- Persona: [`agent/JARVIS.md`](agent/JARVIS.md). Tools: [`agent/permissions.json`](agent/permissions.json). Rebuild with `update` after changes. A running conversation keeps its original persona until `/new`.

Developer notes: [CLAUDE.md](CLAUDE.md).
