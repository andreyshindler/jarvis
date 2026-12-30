# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

JARVIS: a personal voice/text assistant web page whose "brain" is **Claude Code** running
headless in a Docker container on a VPS, supervised by **tmux**. (It used to be a front-end
for an OpenClaw gateway; the page still speaks the small slice of the OpenClaw WebSocket
protocol it was written for, and the bridge emulates it.)

```
browser (app/jarvis.html) ──HTTPS/WSS──> nginx ──> container "jarvis" :18788
                                                      app/jarvis_proxy.py  (aiohttp bridge)
                                                        └─ per message: claude -p --resume <id> (cwd /agent)
```

- **[app/jarvis.html](app/jarvis.html)** — the entire frontend: one self-contained HTML file, no framework, no bundler, no npm.
- **[app/jarvis_proxy.py](app/jarvis_proxy.py)** — the bridge: login, sessions, page, uploads, Tuya + history endpoints, WebSocket → Claude Code.
- **[app/set_password.py](app/set_password.py)** — sets the web login (`./scripts/jarvis.sh passwd`).
- **[agent/](agent/)** — Claude's workspace inside the container (`/agent`):
  - [JARVIS.md](agent/JARVIS.md) — persona/system prompt (`--append-system-prompt-file`)
  - [permissions.json](agent/permissions.json) — tool allowlist (`--allowedTools` / `--disallowedTools`)
  - [tools/tuya.py](agent/tools/tuya.py) — Tuya CLI Claude may run; also imported by the bridge
  - [tools/brain.py](agent/tools/brain.py) — read-only search/read of the owner's Second Brain wiki (`/agent/brain`)
  - [tools/schedule.py](agent/tools/schedule.py) — reminders / scheduled tasks CLI Claude may run (`/data/schedules.json`); the bridge imports it and calls `take_due()`
  - `memory/` — Jarvis's own notes (bind-mounted from `./memory` on the host): `notes.md` (long-term facts, loaded into every new process's prompt) and `journal/YYYY-MM-DD.md` (written by the bridge)
- **[Dockerfile](Dockerfile)**, **[docker-compose.yml](docker-compose.yml)**, **[docker/](docker/)** — image, tmux layout ([start.sh](docker/start.sh)), [jarvis-claude](docker/jarvis-claude).
- **[scripts/jarvis.sh](scripts/jarvis.sh)** — host helper: `up | down | attach | login | passwd | logs | status | shell | update | new-chat | autoupdate on|off|status | azure-key | telegram | brain [path|off|write on|off|share [user]] | backup now|on|off|status|key|restore`.
- **[scripts/backup.sh](scripts/backup.sh)** — encrypted backup (openssl AES-256, passphrase in `~/.config/jarvis/backup.key`) of `data/` (minus logs/uploads), `memory/`, `.env` and the `claude-home` volume into `~/jarvis-backups`, newest 14 kept; nightly via cron (`jarvis.sh backup on`, 03:17).
- **[scripts/auto-update.sh](scripts/auto-update.sh)** — cron job (every minute): fast-forwards to `origin/main` and rebuilds when it changed; won't retry a commit that failed. Pull-based, so no inbound port or SSH key in GitHub. **Merging to main deploys.**
- **[nginx-jarvis.conf](nginx-jarvis.conf)** — location blocks for the VPS `server {}`.

## Deployment (VPS: srv1515969.hstgr.cloud, user: komodo, repo at ~/jarvis)

```bash
# Ship a change: push/merge to main. With auto-update on (./scripts/jarvis.sh autoupdate on),
# the VPS checks GitHub every minute and runs `docker compose up -d --build` on new commits.
# Log: ~/jarvis/data/logs/auto-update.log. Manual fallback:
ssh komodo@srv1515969.hstgr.cloud 'cd ~/jarvis && ./scripts/jarvis.sh update'

# Watch it live (tmux: 0 bridge, 1 chat transcript, 2 claude shell; Ctrl-b d to detach)
ssh -t komodo@srv1515969.hstgr.cloud 'cd ~/jarvis && ./scripts/jarvis.sh attach'
```

Page served at `https://srv1515969.hstgr.cloud/jarvis`. First-time setup and migration: [README.md](README.md).

## Architecture

### jarvis.html

All logic is inline JavaScript in a single file. Key sections:

- **Config** — `cfg.g/s` wrappers over `localStorage`, prefixed `j_`. Defaults pre-filled for this VPS.
- **Login** — POSTs `{username, password}` to `/jarvis-api/login`, gets `{token}` back (the bridge also sets an HttpOnly cookie), stored in `sessionStorage` as `j_session`. WebSocket URL includes `?session=TOKEN`.
- **Keypair** — Ed25519 keypair generated via Web Crypto and sent in the `connect` frame. Vestigial from OpenClaw: the bridge ignores it.
- **Connection flow** — `connect()` opens `wss://host/jarvis/?session=TOKEN`. Bridge sends `connect.challenge`, page answers `connect`, bridge replies `hello-ok`, UI unlocks.
- **Reconnecting** — a closed socket is not a logout (phones drop it in the background, deploys restart the bridge): `connectionLost()` asks `/config` and shows the login screen only on 401; otherwise `scheduleReconnect()` (1, 2, 4… 15 s, only while visible). On `visibilitychange` → visible: reconnect at once if closed, or send a `ping` req (bridge answers `res ok`) and reconnect if nothing comes back in 4 s. On shutdown the bridge closes all page sockets (1012) so they reconnect to the new version right away.
- **Self-update** — the bridge serves the page with `__JARVIS_VERSION__` replaced by a hash of `jarvis.html` (`PAGE_VERSION`) and sends the same hash in `hello-ok`. If they differ (a deploy happened while the page or home-screen app stayed open), `needsUpdate()` keeps the input box text in `sessionStorage` (`j_draft`), lets a spoken reply finish and reloads; `j_reloaded_for` prevents a reload loop.
- **Messaging** — `chat.send` with `{message, idempotencyKey, sessionKey:"default"}`; bridge acks with a `res` immediately (clears the page's 120 s timer), streams the reply as `jarvis.delta` events (`{text, block}`; `block` changes after a tool call) while Claude writes it, and finally sends a `chat` event with `state:"final"`. `streamDelta()` shows/speaks deltas as they come (see TTS); the final event then only closes the reply (`streamFinish()`), or takes the old path if no deltas arrived. `extractText()` reads `payload.message.content[0].text`. `jarvis.error` events show as system messages; `jarvis.status` events (`payload.label`, e.g. "Searching the web…") are shown next to the typing dots via `setTypingLabel()`. A final event with `payload.jarvis.devicesChanged` shows the "Device updated" toast and refreshes the smart-home panel.
- **TTS** — `POST /jarvis-api/tts` `{voice_id, text, model_id, voice_settings}`; the bridge speaks with Edge TTS or ElevenLabs (see bridge) and answers in ElevenLabs' `/with-timestamps` JSON shape. `stripMarkdown(text)` is **always** called first. `ttsChunks()` splits a reply into sentence chunks of roughly doubling size; `speak()` requests them all at once and `playTts()` plays them in order, so speech starts after the first sentence is synthesized. Streamed replies use the same sizes incrementally (`streamFlush()`): the first finished sentence (≥12 chars) is sent to TTS while Claude is still writing, later chunks once they are as long as everything queued before them, at most `TTS_MAX_CHUNKS`. Words appear in sync via `requestAnimationFrame` + character alignment. `audioQ` promise chain prevents overlap. Voice: `j_elv` → `srvKeys.elv` → Adam fallback (`pNInz6obpgDQGcFmaJgB`). TTS is used only if `srvKeys.tts` (server has a key).
- **iOS audio** — Shared `AudioContext` (`getAudioCtx()`). `unlockAudioCtx()` plays a silent buffer **synchronously** on first gesture, Send click and MIC click. `decodeAudioData` callback form. `await resumeAudioCtx()` right before `src.start()`. Playback never waits on audio for long (`withTimeout`): if the context isn't running 1.5 s after resume (iOS leaves it `interrupted` while the camera/mic is in use), the chunk's text is shown unspoken and an interrupted context is replaced; a guard ends a chunk at duration + 3 s if `onended` never fires. Otherwise a stuck context hid every reply's text, since text is revealed as it's spoken. On iPhone/iPad (`IS_IOS`) the mic visualiser doesn't open its own microphone capture/AudioContext.
- **Voice input** — Web Speech API; **Auto** / **Hold** modes (`#mic-mode`). Recognition is always continuous; AUTO sends after `MIC_SILENCE_MS` (1.8 s) without new speech, HOLD waits for a second MIC press. Chrome's early `no-speech` timeouts are retried silently for up to `MIC_LISTEN_MS` (20 s) until the user stops the mic, then one friendly message. Space toggles mic when the chat box is empty or nothing is focused (not inside other fields). Language `lang` (default `he-IL`): HE/EN button next to AUTO, or in settings.
- **iPhone safe area** — the page is drawn under the status bar (`black-translucent` + `viewport-fit=cover`), so `body`, `#ov` and `#login-screen` have `padding-top: env(safe-area-inset-top)`; without it the top bar (CFG, MUTE, DB) hides behind the clock in the home-screen app.
- **Look** — fonts Heebo (text, Hebrew + Latin) and Orbitron (the JARVIS name) are vendored in `app/fonts/` (SIL OFL) and served by the bridge at `/jarvis-api/fonts/*` (public). Top bar: icon buttons (`ICON_SPEAKER`/`ICON_MUTED` for mute). The avatar panel is a compact card: small reactor (`#circle`, `#viz` drawn around it) + greeting/clock (`updateHero()`) + state (`#circle-sub`, via `setCircle()` and `CIRCLE_LABELS`). Messages are bubbles (`.msg.user` right, `.msg.ai` left; `.msg-hdr` holds a tag such as ⏰ for reminders, `.msg-meta` the time). Quick-action chips (`CHIPS`: briefing, smart home, reminders, "what do you see" — opens the camera first). Input bar: one big round button that is the mic, or Send once there is text (`syncInputButtons()` → `#inp-area.has-text`; `.rec` keeps the mic while recording).
- **Interface language** follows the mic language (`L(he, en)`, `applyLang()`): chips, greeting, state, placeholder, tags; the avatar card, chips and input bar get `dir=rtl` in Hebrew.
- **Hebrew / RTL** — `dir="auto"`, `unicode-bidi: plaintext`, `:dir(rtl)` CSS.
- **Camera PiP** — draggable (`#cam-drag-bar`, position in `j_campip`). Frames max 800 px, JPEG 0.7. `POST /jarvis-api/upload-image` → bridge saves to `/data/uploads/<uuid>.jpg` and returns `{url:"upload://<file>"}` → page appends `[Camera image: upload://…]` to the message.
- **Server config** — `GET /jarvis-api/config` returns `{tts_available, elevenlabs_voice}` from `/data/apikeys.json` (never the key).
- **Smart home panel / history** — `/jarvis-api/tuya/*`, `/jarvis-api/db/queries`.
- **Notifications** — `jarvis.notify` events (`{kind: reminder|task|notice, text, speak, late, devicesChanged}`) → `showNotify()`: reminders/task results become a spoken Jarvis bubble tagged ⏰ REMINDER / ⏱ SCHEDULED (late ones from the outbox are shown, not spoken); notices are system lines.
- **Home-screen app** — `<link rel=manifest>` → `/jarvis-api/manifest.webmanifest`, icons in `app/icons/` (`/jarvis-api/icons/*`, public). On load without `j_session`, the page asks `/jarvis-api/session`, which returns the token of a valid 30-day HttpOnly cookie, so the installed app doesn't ask for the password each launch. LOG OUT (settings) calls `/logout`. Settings also show Azure usage this month (`/config` → `azure_usage`).
- **Debug panel** — shows all raw WebSocket frames.

### jarvis_proxy.py (bridge)

- Listens on `0.0.0.0:18788` in the container; compose publishes it on `127.0.0.1:18788` only.
- State in `/data` (host `./data`): `jarvis-auth.json`, `sessions.json` (token → expiry), `claude-session.json`, `apikeys.json`, `jarvis.db`, `uploads/`, `logs/{bridge,chat}.log`.
- **Auth** — PBKDF2-SHA256 with random salt (`pbkdf2_sha256$iters$salt$hash`); old fixed-salt hashes still verify. Login rate limit: 5 failures / 15 min per IP (`X-Real-IP`) → 429. Sessions expire (`JARVIS_SESSION_TTL_DAYS`). Token accepted from cookie or `?session=`.
- **Claude** — `ClaudeAgent` keeps one `claude -p --input-format stream-json --output-format stream-json --verbose --permission-mode dontAsk` process running + `agent_policy_args()` (+ `--model`, `--resume <id>`), cwd `/agent`; each message is one line on its stdin (text + base64 image blocks) and the turn ends at the `result` event. One is started at bridge startup, so no message waits for the CLI to boot (~1-1.5 s saved per message). The process is replaced when `JARVIS.md`/`permissions.json`/the model change, when the transcript changed outside the bridge (tmux window 2), after a failed or timed-out turn, on `/new`, and after `JARVIS_CLAUDE_IDLE_SEC` (30 min) idle (restarted in the background). `JARVIS_CLAUDE_KEEPALIVE=0` = old one-process-per-message mode. An `asyncio.Lock` serializes turns (one shared conversation). Session id saved from `system`/`result` events. Failed resume → retries once with a new conversation. `/new` or `/reset` starts a new conversation.
- **Streaming** — `--include-partial-messages` (unless `JARVIS_STREAM=0`); `stream_event` text deltas → `on_delta` → `jarvis.delta` to the asking WebSocket.
- **Notifications** — `notify_owner()` sends `jarvis.notify` to every connected page (`clients`), keeps it in `/data/outbox.json` (24 h) when none is open and flushes it on the next `connect`, and also sends it to Telegram if `telegram_bot_token` + `telegram_chat_id` are in `apikeys.json` (`./scripts/jarvis.sh telegram`; `JARVIS_TELEGRAM_URL` overrides the endpoint for tests). Used for reminders, scheduled-task results and Azure quota warnings.
- **Telegram conversation** — `telegram_loop()` long-polls `getUpdates` (no webhook or inbound port; offset kept in `/data/telegram-state.json`, so nothing is answered twice; on a first start messages older than 10 min are skipped). Only messages from the saved `telegram_chat_id` are answered; others are logged and ignored. `telegram_handle()`: text → `agent.ask("(Telegram) …")` (same shared conversation, so the lock serializes it with the page); a photo (largest size ≤ 2 MB) is sent as an image and kept in `uploads/`; a voice message (≤ 60 s, OGG/Opus) is transcribed by `azure_transcribe()` (Azure Speech short-audio REST, same key as Azure TTS, languages `JARVIS_STT_LANGS`, seconds counted per month in `tts-usage.json` → `stt_seconds`, stops at `JARVIS_AZURE_STT_MONTHLY_SEC`; `JARVIS_AZURE_STT_URL` overrides for tests) and sent as "(Telegram voice message, transcribed) …". "typing…"/"recording voice…" is shown while Claude works. Replies go back to Telegram only: text, and for voice messages (`JARVIS_TELEGRAM_VOICE_REPLY` = voice|always|never) also a voice note (`speech_audio()`: Azure or Edge MP3 → `sendVoice`, reply as caption). `/new` works there too. `JARVIS_TELEGRAM_CHAT=0` = notifications only. 409 (another `getUpdates`, e.g. the setup command) → back off 30 s; the token is never logged.
- **Scheduler** — `scheduler_loop()` calls `schedule.take_due()` every `JARVIS_SCHEDULE_TICK_SEC` (15 s). A reminder is delivered as written; a task is run through `agent.ask()` (same conversation, message prefixed `[Scheduled task, <time>]`) and its reply delivered. Times are local (`JARVIS_TZ`, default `Asia/Jerusalem`; the image sets `TZ` and installs `tzdata`). One-time items run even if late; daily items more than 15 min late (bridge down) are skipped to the next occurrence.
- **Memory / journal** — the prompt is built per process by `build_system_prompt()` into `/data/system-prompt.md`: `JARVIS.md` + `memory/notes.md` (≤ 8000 chars) + `brain/overview.md` (≤ 7000) + the "Saving to the Second Brain" section when `JARVIS_BRAIN_WRITE=1` (which also adds `Write(brain-inbox/**)` to the allowlist in `agent_policy_args()`). Notes aren't part of `_policy_sig()`: a running process keeps the prompt it started with (it wrote the notes itself), the next one (idle recycle, `/new`, restart) gets the new ones. `journal_loop()` (every 5 min) runs `write_missing_journals()`: for each finished local day in the last `JARVIS_JOURNAL_DAYS` with no file yet, the day's `queries` rows (source from the `[telegram]`/`[scheduled]` prefix, camera markers replaced) go to `memory/journal/YYYY-MM-DD.md`, so a day is written just after midnight and filled in after downtime. The Second Brain (separate project, user `brain`) reads `memory/journal/` and `brain-inbox/` and files them itself (`jarvis.sh brain share` prints the ACL commands).
- **Status / devices** — each `tool_use` in Claude's stream → `jarvis.status` `{message, label}` (`_tool_label()`); a Bash `tools/tuya.py set` marks the reply `devicesChanged`.
- **TTS** — `handle_tts` caps text at 5000 chars and always answers in ElevenLabs' `/with-timestamps` JSON shape. `_tts_engines()` gives the engines to try in order: `JARVIS_TTS_HE` (default `auto` = `azure` if its key is saved, else `edge`) / `JARVIS_TTS_EN` (default `elevenlabs`), then, with `JARVIS_TTS_FALLBACK=auto`, `azure` and `edge`. **Azure** = Azure Speech REST (`azure_speech_key` + `azure_speech_region` in `apikeys.json`, saved with `./scripts/jarvis.sh azure-key`; free tier F0: 500k chars/month, 20 requests/min; `JARVIS_AZURE_TTS_URL` overrides the endpoint for tests). Characters sent are counted per UTC month in `/data/tts-usage.json`; at 80/95/100% of `JARVIS_AZURE_MONTHLY_CHARS` (500000) the owner is notified, and at 100% Azure is skipped until the next month; it returns no word timings (`alignment: null`), so the page spreads words over the audio duration. **Edge** = `edge-tts` (same Microsoft voices, free, no key, unofficial; from this VPS often 5-15 s slow, so `edge_speak()` is hedged: after `JARVIS_EDGE_HEDGE_SEC` (1.5 s) an identical request is raced). Voices for both: `JARVIS_EDGE_VOICE_HE` (`he-IL-AvriNeural`) / `JARVIS_EDGE_VOICE_EN` (`en-GB-RyanNeural`); Hebrew text first goes through `app/hebrew_text.py` (vendored from hebrew-voice-generator). **ElevenLabs** reads the key from `apikeys.json` per request and validates voice/model ids (`JARVIS_ELEVENLABS_URL` overrides the endpoint for tests); Hebrew uses `JARVIS_TTS_MODEL_HE` (default `eleven_v3`, stability only). `TTS ok` log lines include the engine and time. Keys never leave the server.
- **Replies go only to the WebSocket that sent the message.** Every exchange is logged to SQLite (real usage + `total_cost_usd`) and `logs/chat.log` (tmux window 1).
- **Images** — `extract_images()` only accepts `[0-9a-f]{32}.(jpg|png)` names from `/data/uploads`; uploads are pruned after `JARVIS_UPLOAD_RETENTION_DAYS`. Uploads are not publicly served.

### Container / tmux

- Image: node:22 + python venv (aiohttp, edge-tts) + `@anthropic-ai/claude-code` + tmux, user `jarvis` (uid = host user), `tini` → [docker/start.sh](docker/start.sh).
- tmux session `jarvis`: window 0 `bridge` (auto-restart loop), 1 `chat` (`tail -F chat.log`), 2 `claude` (run `jarvis-claude` to open the web conversation interactively with the same persona/allowlist).
- Volumes: `./data:/data`, `./memory:/agent/memory`, `./brain-inbox:/agent/brain-inbox` (items for the Second Brain, writable by Claude only with `JARVIS_BRAIN_WRITE=1`), `${JARVIS_BRAIN_WIKI:-./brain}:/agent/brain:ro` (the owner's Second Brain wiki, another project on the same VPS, **read-only**; `jarvis.sh brain` checks the host user can read it, prints the `setfacl` commands if not, writes `JARVIS_BRAIN_WIKI` to `.env` and recreates the container), named `claude-home:/home/jarvis` (Claude login + transcripts). Hardening: `cap_drop: ALL`, `no-new-privileges`, mem/pids limits, no docker socket.
- Claude auth: subscription login via `./scripts/jarvis.sh login` (persists in `claude-home`), or `CLAUDE_CODE_OAUTH_TOKEN` in `.env` from `claude setup-token`.

## Rules for future changes

- **The Second Brain stays read-only for Jarvis**: keep the `:ro` mount, allow only `Read(brain/**)` and `tools/brain.py` (which never writes and refuses paths that resolve outside the wiki); never add `Write`/`Edit` rules for `brain/` and never mount the whole second-brain repo (its own `CLAUDE.md` would load as instructions).
- **Tool permissions live in `agent/permissions.json` and are passed as CLI flags.** Do not move them into `agent/.claude/settings.json`: Claude Code ignores workspace permission rules until the folder is trusted interactively, so headless Jarvis would silently lose its tools. Keep `--permission-mode dontAsk` so anything not allowed is denied, and never allow general `Bash`, reads of `/data`, or `~/.claude`.
- Persona changes go in `agent/JARVIS.md`. Note: a conversation keeps the system prompt it started with; use `/new` to pick up changes.
- **TTS text must always go through `stripMarkdown()`** before ElevenLabs.
- **Replies are routed per WebSocket in the bridge.** Do not add browser-side filtering. Only `notify_owner()` (reminders, scheduled tasks, warnings — nobody asked for them at that moment) goes to every connected page.
- **iOS audio**: `unlockAudioCtx()` synchronously inside click/touch handlers; `decodeAudioData` callback form; `await resumeAudioCtx()` right before `src.start()`.
- **Camera images**: the bridge (`extract_images`) is the only place image bytes are read and sent to Claude. Don't send base64 over the WebSocket from the browser.
- **ElevenLabs key never reaches the browser.** It lives in `/data/apikeys.json` and is used only by the bridge's `/tts`. Don't add it back to `/config` or localStorage. `DEF.elv` must stay `''`.
- The bridge must keep emulating: `connect.challenge` → `connect` → `res{id:'init',ok:true}`; `chat.send` → immediate `res` → `chat` event `state:"final"`.
- Test bridge changes locally with a fake `claude` (set `CLAUDE_BIN`, `JARVIS_DATA`, `JARVIS_AGENT_DIR`, `JARVIS_COOKIE_SECURE=0`, `JARVIS_PORT`).
