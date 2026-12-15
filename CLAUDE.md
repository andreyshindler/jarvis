# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

A standalone, no-build web chat interface for a self-hosted [OpenClaw](https://openclaw.ai) AI gateway running on a VPS. The user also accesses OpenClaw via Telegram — this page is an additional channel, not a replacement.

- **[jarvis.html](jarvis.html)** — the entire frontend: one self-contained HTML file, no framework, no bundler, no npm.
- **[jarvis-proxy.py](jarvis-proxy.py)** — Python aiohttp proxy (port 18788): handles login, issues session tokens, signs the OpenClaw challenge with the real CLI device keypair, proxies WebSocket frames bidirectionally.
- **[nginx-jarvis.conf](nginx-jarvis.conf)** — nginx location blocks to paste into the existing VPS `server {}`.
- **[jarvis-proxy.service](jarvis-proxy.service)** — systemd unit for the proxy.

## Deployment (VPS: srv1515969.hstgr.cloud, user: komodo)

```bash
# Deploy frontend only
scp jarvis.html komodo@srv1515969.hstgr.cloud:/home/komodo/projects/jarvis/jarvis.html

# Deploy proxy (requires restart)
scp jarvis-proxy.py komodo@srv1515969.hstgr.cloud:/home/komodo/projects/jarvis/jarvis-proxy.py
ssh -t komodo@srv1515969.hstgr.cloud sudo systemctl restart jarvis-proxy

# Deploy both at once
scp jarvis.html jarvis-proxy.py komodo@srv1515969.hstgr.cloud:/home/komodo/projects/jarvis/
ssh -t komodo@srv1515969.hstgr.cloud sudo systemctl restart jarvis-proxy

# Check logs
sudo journalctl -u jarvis-proxy.service -f
```

Page served at `https://srv1515969.hstgr.cloud/jarvis/`.

## Architecture

### jarvis.html

All logic is inline JavaScript in a single file. Key sections:

- **Config** — `cfg.g/s` wrappers over `localStorage`, prefixed `j_`. Defaults pre-filled for this VPS.
- **Login** — POSTs `{username, password}` to `/jarvis-api/login`, gets `{token}` back, stored in `sessionStorage` as `j_session` (survives refresh, cleared on tab close). WebSocket URL includes `?session=TOKEN`.
- **Keypair** — Ed25519 keypair generated once via Web Crypto API, persisted in `localStorage` as JWK (`j_kp`). The browser sends a connect frame but the proxy intercepts and replaces it with a signed one using the server-side CLI device keypair.
- **Connection flow** — `connect()` opens a WebSocket to `wss://host/jarvis/?session=TOKEN`. Proxy handles the OpenClaw challenge/auth. On `hello-ok` the UI unlocks. `pending = {}` reset on close.
- **Messaging** — `chat.send` RPC with `{message, idempotencyKey, sessionKey:"default"}`. Only `chat` events with `state:"final"` and `message.role:"assistant"` are rendered. `extractText()` reads `payload.message.content[0].text`.
- **Multi-device routing** — handled entirely in the proxy (`awaiting_chat` counter). The browser renders whatever the proxy sends — no client-side filtering.
- **TTS** — ElevenLabs `/v1/text-to-speech/{voice_id}/with-timestamps`. `stripMarkdown(text)` is **always** called before sending to ElevenLabs. Words appear in the bubble in sync as audio plays via `requestAnimationFrame` + character alignment timing. `audioQ` promise chain prevents overlap. Voice resolved via `getElv()`: user-saved (`j_elv` in localStorage) → server default (`srvKeys.elv` from `/config`) → hardcoded Adam fallback (`pNInz6obpgDQGcFmaJgB`). ElevenLabs key resolved via `getElk()`: server key (`srvKeys.elk`) → localStorage fallback.
- **iOS audio** — Shared `AudioContext` (`getAudioCtx()`). `unlockAudioCtx()` plays a silent 1-sample buffer **synchronously** (no `.then()`, no `await`) on first user gesture via `onFirstGesture` listener. Called again explicitly on Send click and MIC click. `decodeAudioData` uses callback form for iOS < 14.5 compat. `await resumeAudioCtx()` called immediately before `src.start()`.
- **Voice input** — Web Speech API mic button. Two modes toggled by `#mic-mode`: **Auto** (silence auto-sends) and **Hold** (continuous, manual stop). Space bar toggles mic when input is empty. Language (EN/HE) configurable in settings, saved to `cfg` as `lang`.
- **Hebrew / RTL** — `dir="auto"` on textarea and `.msg-body`. `unicode-bidi: plaintext` on `.msg-body`. CSS `:dir(rtl)` zeroes letter-spacing and right-aligns. Font stack includes `'Arial Hebrew'`.
- **Camera PiP** — Draggable via pointer events on `#cam-drag-bar`. Position saved/restored from `localStorage` (`j_campip`). Frames captured at max 800px wide, JPEG 0.7 quality. Upload flow: `POST /jarvis-api/upload-image?session=TOKEN` → proxy saves to `/home/komodo/projects/jarvis/uploads/<uuid>.jpg` → browser gets back `{url}` → URL embedded in message as `[Camera image: https://...]`.
- **Server config** — after login (and on session restore), `fetchServerConfig()` calls `GET /jarvis-api/config?session=TOKEN` and populates `srvKeys.elk` / `srvKeys.elv` from `/home/komodo/projects/jarvis/apikeys.json`. The ElevenLabs API key is never stored in the browser.
- **Debug panel** — toggle shows all raw inbound/outbound WebSocket frames.

### jarvis-proxy.py

- Runs on `127.0.0.1:18788` via systemd (`jarvis-proxy.service`, user: komodo).
- Sessions persisted to `~/.openclaw/jarvis-sessions.json` (survive proxy restart).
- Auth config: `~/.openclaw/jarvis-auth.json` (`{username, pass_hash}`). Password hashed with PBKDF2-SHA256, salt `jarvis-proxy-v1`, 100k iterations.
- Device keypair: `~/.openclaw/jarvis-device.json` — must be the **real CLI device** converted from `~/.openclaw/identity/device.json` (PEM → raw base64url). Token in `openclaw.json` is bound to device `6dcd8a37...`; any other device causes `DEVICE_AUTH_DEVICE_ID_MISMATCH`.
- Signature: signs `v3|deviceId|clientId|clientMode|role|scopes|signedAtMs|token|nonce|platform|deviceFamily` joined by `|`. Function: `sign_device_auth()`.
- **Multi-device routing** — `awaiting_chat` counter per WebSocket session. Incremented when browser sends `chat.send`, decremented on `state:"final"` chat event. Non-matching sessions' chat events are dropped — prevents other open devices from receiving responses.
- **API keys** — `GET /config?session=TOKEN` reads `/home/komodo/projects/jarvis/apikeys.json` and returns `{elevenlabs_key, elevenlabs_voice}`. Format: `{"elevenlabs": "xi_...", "elevenlabs_voice": "voiceId"}`. File must be `chmod 600`.
- **Image upload** — `POST /upload-image?session=TOKEN` accepts `{data: "data:image/jpeg;base64,..."}`, saves to `UPLOAD_DIR` (`/home/komodo/projects/jarvis/uploads/`), returns `{url}`. 2 MB limit.
- **Camera image injection** — `_inject_camera_image(obj)` called on every `chat.send`. Detects `[Camera image: URL]` pattern in message text, reads the file from `UPLOAD_DIR`, replaces the tag with `[image: URL]`, and injects `params.attachments = [{name, mimeType, url, data}]` with both the public URL and raw base64. This runs in the proxy so Claude receives actual image bytes regardless of what the browser sends.
- Message forwarding blocked until `hello-ok` (`connected = True`). Browser's own `connect` frames are dropped.

### nginx-jarvis.conf

Inside the VPS `server {}` block (file: `/etc/nginx/sites-enabled/strava-bot`):
- `location /jarvis-api/` → `http://127.0.0.1:18788/` (HTTP: login + image upload)
- `location /jarvis/` → `http://127.0.0.1:18788/ws` (WebSocket, upgrade headers set, 3600s timeouts)
- `location = /jarvis` → static HTML via `root /home/komodo/projects/jarvis; try_files /jarvis.html =404`
- `location /jarvis-uploads/` → `alias /home/komodo/projects/jarvis/uploads/` (camera snapshots served to AI)

## OpenClaw WebSocket Protocol (v3)

- **Frame types:** `{type:"req", id, method, params}` / `{type:"res", id, ok, payload|error}` / `{type:"event", event, payload}`
- **Handshake:** server sends `connect.challenge` → proxy signs full v3 payload with CLI device key → sends `connect` with `auth.token` + `device` → server replies with `hello-ok`
- **Send message:** `chat.send` with `{message, idempotencyKey, sessionKey}`
- **Response events:** `{type:"event", event:"chat", payload:{state:"final", message:{role:"assistant", content:[{type:"text", text:"..."}]}}}`
- **Gateway default port:** `18789` (loopback only; nginx → proxy → gateway)
- **Client identity:** `{id:"webchat-ui", version:"1.0.0", platform:"web", mode:"webchat"}` — must match paired device in `~/.openclaw/devices/paired.json`

## Rules for future changes

- **TTS text must always go through `stripMarkdown()`** before being sent to ElevenLabs. Never pass raw AI response text directly to TTS.
- **Multi-device isolation is in the proxy** (`awaiting_chat` counter). Do not reintroduce browser-side counters.
- **iOS audio**: `unlockAudioCtx()` must be called **synchronously** inside click/touch handlers — never inside `.then()` or `async` functions. Use `decodeAudioData` callback form. Call `await resumeAudioCtx()` immediately before `src.start()`.
- **Camera injection**: `_inject_camera_image()` in the proxy is the canonical place to handle image data. Do not try to send raw base64 from the browser — the proxy reads the saved file and injects `{url, data}` into `params.attachments`. Confirmed working end-to-end.
- **ElevenLabs key is server-side only** — stored in `apikeys.json`, served via `/config`, never in browser localStorage. Voice ID is user-overridable via settings (`j_elv`). `DEF.elv` must stay `''` (empty) so `cfg.g('elv')` falls through to `srvKeys.elv` when no user override is set.
- Deploy with `scp` after every change to jarvis.html or jarvis-proxy.py.
- After changing jarvis-proxy.py always restart: `sudo systemctl restart jarvis-proxy` (use `ssh -t` for interactive sudo).
