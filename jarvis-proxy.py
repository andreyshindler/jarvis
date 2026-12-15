#!/usr/bin/env python3
"""
JARVIS Proxy — sits between the browser and OpenClaw gateway.
- Verifies username/password login, issues a session token
- Signs the OpenClaw challenge with a server-side Ed25519 keypair
- Injects auth token + device identity (browser never sees either)
- Proxies all WebSocket frames bidirectionally

Requires: pip3 install aiohttp cryptography
Auth config:    ~/.openclaw/jarvis-auth.json
Device keypair: ~/.openclaw/jarvis-device.json  (auto-generated on first run)
OpenClaw config: ~/.openclaw/openclaw.json
"""

import asyncio, json, os, secrets, hashlib, hmac, logging, base64, time as time_module, socket, sqlite3
import aiohttp, uuid as uuid_module
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding, PublicFormat, PrivateFormat, NoEncryption
)

PORT          = 18788
OPENCLAW_WS   = 'ws://127.0.0.1:18789/'
AUTH_FILE     = os.path.expanduser('~/.openclaw/jarvis-auth.json')
OPENCLAW_CFG  = os.path.expanduser('~/.openclaw/openclaw.json')
DEVICE_FILE   = os.path.expanduser('~/.openclaw/jarvis-device.json')
SESSIONS_FILE = os.path.expanduser('~/.openclaw/jarvis-sessions.json')
APIKEYS_FILE  = '/home/komodo/projects/jarvis/apikeys.json'
DB_FILE       = '/home/komodo/projects/jarvis/jarvis.db'
UPLOAD_DIR    = '/home/komodo/projects/jarvis/uploads'
UPLOAD_BASE   = 'https://srv1515969.hstgr.cloud/jarvis-uploads'
UPLOAD_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.chmod(UPLOAD_DIR, 0o755)  # nginx (www-data) must be able to read this dir

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('jarvis-proxy')


# ── Query database ────────────────────────────────────────────────────────────

def _db_init():
    con = sqlite3.connect(DB_FILE)
    con.execute('''CREATE TABLE IF NOT EXISTS queries (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        ts            TEXT    NOT NULL,
        user_input    TEXT,
        jarvis_output TEXT,
        input_tokens  INTEGER,
        output_tokens INTEGER,
        total_tokens  INTEGER,
        cost_usd      REAL
    )''')
    con.commit()
    con.close()

_db_init()

def _db_write(user_input, jarvis_output, input_tokens, output_tokens, cost_usd):
    ts = time_module.strftime('%Y-%m-%d %H:%M:%S', time_module.gmtime())
    total = (input_tokens or 0) + (output_tokens or 0) or None
    con = sqlite3.connect(DB_FILE)
    con.execute(
        'INSERT INTO queries (ts, user_input, jarvis_output, input_tokens, output_tokens, total_tokens, cost_usd) VALUES (?,?,?,?,?,?,?)',
        (ts, user_input, jarvis_output, input_tokens, output_tokens, total, cost_usd)
    )
    con.commit()
    con.close()

def db_log_query(user_input, jarvis_output, input_tokens=None, output_tokens=None, cost_usd=None):
    try:
        loop = asyncio.get_event_loop()
        loop.run_in_executor(None, _db_write, user_input, jarvis_output, input_tokens, output_tokens, cost_usd)
    except Exception as e:
        log.error('db_log_query failed: %s', e)


# ── Tuya IoT Cloud ────────────────────────────────────────────────────────────

_tuya_creds = None  # reset on every proxy restart

def _get_tuya_creds():
    global _tuya_creds
    if _tuya_creds is None:
        with open(APIKEYS_FILE) as f:
            keys = json.load(f)
        _tuya_creds = {
            'client_id':     keys['tuya_client_id'].strip(),
            'client_secret': keys['tuya_client_secret'].strip(),
            'uid':           keys.get('tuya_uid', '').strip(),
            'region':        keys.get('tuya_region', 'eu').strip(),
        }
    return _tuya_creds

_tuya_token = None
_tuya_token_expires = 0.0
_tuya_http = None

def _tuya_base_url(region):
    return 'https://openapi.tuyaeu.com' if region == 'eu' else 'https://openapi.tuyaus.com'

async def _get_tuya_http():
    global _tuya_http
    if _tuya_http is None or _tuya_http.closed:
        # Force IPv4 — Tuya API does not support IPv6 whitelisting
        connector = aiohttp.TCPConnector(family=socket.AF_INET)
        _tuya_http = aiohttp.ClientSession(connector=connector)
    return _tuya_http

def _tuya_sign(client_id, client_secret, access_token, timestamp, method, path, body=''):
    body_hash = hashlib.sha256(body.encode('utf-8')).hexdigest()
    str_to_sign = '\n'.join([method.upper(), body_hash, '', path])
    message = client_id + access_token + timestamp + str_to_sign
    return hmac.new(client_secret.encode('utf-8'), message.encode('utf-8'), hashlib.sha256).hexdigest().upper()

async def _tuya_request(method, path, body=None, with_token=True):
    creds = _get_tuya_creds()
    base  = _tuya_base_url(creds['region'])
    token = (await _tuya_get_token()) if with_token else ''
    ts    = str(int(time_module.time() * 1000))
    body_str = json.dumps(body) if body else ''
    sign = _tuya_sign(creds['client_id'], creds['client_secret'], token, ts, method, path, body_str)
    headers = {
        'client_id':    creds['client_id'],
        'access_token': token,
        'sign':         sign,
        'sign_method':  'HMAC-SHA256',
        't':            ts,
        'Content-Type': 'application/json',
    }
    http = await _get_tuya_http()
    async with http.request(method, base + path, headers=headers, data=body_str or None) as resp:
        data = await resp.json(content_type=None)
    if not data.get('success'):
        raise RuntimeError(f"Tuya error {data.get('code')}: {data.get('msg')}")
    return data.get('result', {})

async def _tuya_get_token():
    global _tuya_token, _tuya_token_expires
    now = time_module.time()
    if _tuya_token and now < _tuya_token_expires - 60:
        return _tuya_token
    result = await _tuya_request('GET', '/v1.0/token?grant_type=1', with_token=False)
    _tuya_token = result['access_token']
    _tuya_token_expires = now + result.get('expire_time', 7200)
    # Auto-populate UID from token response only if not already set in apikeys.json
    if result.get('uid'):
        creds = _get_tuya_creds()
        if not creds['uid']:
            creds['uid'] = result['uid']
            log.info('Tuya UID auto-detected from token: %s', result['uid'])
        else:
            log.info('Tuya UID from apikeys.json: %s', creds['uid'])
    log.info('Tuya token refreshed, expires in %ds', result.get('expire_time', 7200))
    return _tuya_token

def _load_sessions() -> set:
    try:
        with open(SESSIONS_FILE) as f: return set(json.load(f))
    except: return set()

def _save_sessions(s: set):
    with open(SESSIONS_FILE, 'w') as f: json.dump(list(s), f)
    os.chmod(SESSIONS_FILE, 0o600)

sessions: set[str] = _load_sessions()


# ── Device keypair ────────────────────────────────────────────────────────────

def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()

def load_or_create_device():
    if os.path.exists(DEVICE_FILE):
        d = json.load(open(DEVICE_FILE))
        priv_bytes = base64.urlsafe_b64decode(d['privateKey'] + '==')
        private_key = Ed25519PrivateKey.from_private_bytes(priv_bytes)
        return d['deviceId'], private_key, d['publicKey']
    private_key = Ed25519PrivateKey.generate()
    priv_bytes = private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub_bytes  = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    device_id  = secrets.token_hex(16)
    d = {'deviceId': device_id, 'privateKey': b64u(priv_bytes), 'publicKey': b64u(pub_bytes)}
    with open(DEVICE_FILE, 'w') as f: json.dump(d, f)
    os.chmod(DEVICE_FILE, 0o600)
    log.info('Generated new device keypair: %s', DEVICE_FILE)
    return device_id, private_key, d['publicKey']

def sign_device_auth(private_key, device_id: str, client_id: str, client_mode: str,
                     role: str, scopes: list, signed_at_ms: int, token: str,
                     nonce: str, platform: str = 'linux', device_family: str = '') -> str:
    payload = '|'.join([
        'v3', device_id, client_id, client_mode, role,
        ','.join(scopes), str(signed_at_ms), token, nonce, platform, device_family
    ])
    sig = private_key.sign(payload.encode())
    return b64u(sig)

DEVICE_ID, PRIVATE_KEY, PUBLIC_KEY = load_or_create_device()
log.info('Device ID: %s  Public key: %s', DEVICE_ID, PUBLIC_KEY)


# ── Config helpers ────────────────────────────────────────────────────────────

def load_auth():
    with open(AUTH_FILE) as f: return json.load(f)

def load_openclaw_token():
    with open(OPENCLAW_CFG) as f: cfg = json.load(f)
    return cfg['gateway']['auth']['token']

def verify_password(password: str, stored_hash: str) -> bool:
    h = hashlib.pbkdf2_hmac('sha256', password.encode(), b'jarvis-proxy-v1', 100_000).hex()
    return secrets.compare_digest(h, stored_hash)


# ── HTTP: POST /upload-image ─────────────────────────────────────────────────

async def handle_upload(request: web.Request) -> web.Response:
    session_token = request.query.get('session', '')
    if not session_token or session_token not in sessions:
        return web.json_response({'error': 'Unauthorized'}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({'error': 'Invalid JSON'}, status=400)
    raw = data.get('data', '')
    # Expect "data:image/jpeg;base64,<b64>"
    if not raw.startswith('data:image/'):
        return web.json_response({'error': 'Not an image data URL'}, status=400)
    try:
        header, b64 = raw.split(',', 1)
        img_bytes = base64.b64decode(b64 + '==')
    except Exception:
        return web.json_response({'error': 'Bad base64'}, status=400)
    if len(img_bytes) > UPLOAD_MAX_BYTES:
        return web.json_response({'error': 'Image too large'}, status=413)
    ext = 'jpg' if 'jpeg' in header else 'png'
    fname = f"{uuid_module.uuid4().hex}.{ext}"
    fpath = os.path.join(UPLOAD_DIR, fname)
    with open(fpath, 'wb') as f:
        f.write(img_bytes)
    os.chmod(fpath, 0o644)
    url = f"{UPLOAD_BASE}/{fname}"
    log.info('Image uploaded: %s (%d bytes)', fname, len(img_bytes))
    return web.json_response({'url': url})


# ── HTTP: GET /config ────────────────────────────────────────────────────────

async def handle_config(request: web.Request) -> web.Response:
    session_token = request.query.get('session', '')
    if not session_token or session_token not in sessions:
        return web.json_response({'error': 'Unauthorized'}, status=401)
    try:
        with open(APIKEYS_FILE) as f:
            keys = json.load(f)
    except FileNotFoundError:
        return web.json_response({'error': 'apikeys.json not found'}, status=500)
    return web.json_response({
        'elevenlabs_key':    keys.get('elevenlabs', ''),
        'elevenlabs_voice':  keys.get('elevenlabs_voice', 'pNInz6obpgDQGcFmaJgB'),
    })


# ── HTTP: Tuya endpoints ──────────────────────────────────────────────────────

async def handle_tuya_devices(request: web.Request) -> web.Response:
    session_token = request.query.get('session', '')
    if not session_token or session_token not in sessions:
        return web.json_response({'error': 'Unauthorized'}, status=401)
    try:
        await _tuya_get_token()  # ensure UID is populated from token response
        creds = _get_tuya_creds()
        uid = creds['uid']
        result = await _tuya_request('GET', f'/v1.0/users/{uid}/devices')
        devices = result if isinstance(result, list) else result.get('list', result.get('devices', []))
        return web.json_response({'devices': devices})
    except Exception as e:
        log.error('Tuya devices error: %s', e)
        return web.json_response({'error': str(e)}, status=502)

async def handle_tuya_status(request: web.Request) -> web.Response:
    session_token = request.query.get('session', '')
    if not session_token or session_token not in sessions:
        return web.json_response({'error': 'Unauthorized'}, status=401)
    device_id = request.match_info['device_id']
    try:
        result = await _tuya_request('GET', f'/v1.0/iot-03/devices/{device_id}/status')
        return web.json_response({'status': result})
    except Exception as e:
        log.error('Tuya status error: %s', e)
        return web.json_response({'error': str(e)}, status=502)

async def handle_tuya_control(request: web.Request) -> web.Response:
    session_token = request.query.get('session', '')
    if not session_token or session_token not in sessions:
        return web.json_response({'error': 'Unauthorized'}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({'error': 'Invalid JSON'}, status=400)
    device_id = data.get('device_id', '')
    commands  = data.get('commands', [])
    if not device_id or not commands:
        return web.json_response({'error': 'Missing device_id or commands'}, status=400)
    try:
        result = await _tuya_request(
            'POST', f'/v1.0/iot-03/devices/{device_id}/commands',
            body={'commands': commands}
        )
        return web.json_response({'result': result})
    except Exception as e:
        log.error('Tuya control error: %s', e)
        return web.json_response({'error': str(e)}, status=502)


# ── HTTP: POST /login ─────────────────────────────────────────────────────────

async def handle_login(request: web.Request) -> web.Response:
    try: data = await request.json()
    except: return web.json_response({'error': 'Invalid JSON'}, status=400)
    username = data.get('username', '')
    password = data.get('password', '')
    try: auth = load_auth()
    except FileNotFoundError:
        return web.json_response({'error': 'Server not configured'}, status=500)
    if username == auth.get('username') and verify_password(password, auth.get('pass_hash', '')):
        token = secrets.token_urlsafe(32)
        sessions.add(token)
        _save_sessions(sessions)
        log.info('Login OK for %s', username)
        return web.json_response({'token': token})
    log.warning('Login failed for %s', username)
    return web.json_response({'error': 'Invalid credentials'}, status=401)


# ── Camera image injection ───────────────────────────────────────────────────

import re as _re

_CAM_URL_RE  = _re.compile(r'\[Camera image: (https?://\S+)\]')
_TUYA_CMD_RE = _re.compile(r'\[TUYA:([^:\]]+):([^:\]]+):([^\]]+)\]')

async def _execute_tuya_commands_in_text(text):
    """Find [TUYA:device_id:code:value] patterns, execute them, return stripped text."""
    matches = _TUYA_CMD_RE.findall(text)
    for device_id, code, value_str in matches:
        if value_str.lower() == 'true':       v = True
        elif value_str.lower() == 'false':    v = False
        elif value_str.lstrip('-').isdigit(): v = int(value_str)
        else:                                 v = value_str
        try:
            await _tuya_request('POST', f'/v1.0/iot-03/devices/{device_id}/commands',
                                body={'commands': [{'code': code, 'value': v}]})
            log.info('Tuya cmd executed: device=%s code=%s value=%s', device_id, code, v)
        except Exception as e:
            log.error('Tuya cmd failed: device=%s code=%s: %s', device_id, code, e)
    return _TUYA_CMD_RE.sub('', text).strip()

def _inject_camera_image(obj: dict):
    """Replace [Camera image: URL] in chat.send with a real base64 attachment."""
    params = obj.get('params', {})
    message = params.get('message', '')
    m = _CAM_URL_RE.search(message)
    if not m:
        return
    url = m.group(1)
    # Derive local file path from URL
    fname = url.split('/')[-1]
    fpath = os.path.join(UPLOAD_DIR, fname)
    try:
        with open(fpath, 'rb') as f:
            img_bytes = f.read()
        b64 = base64.b64encode(img_bytes).decode()
        img_url = f"{UPLOAD_BASE}/{fname}"
        # Keep URL in message so Claude sees the reference
        clean_msg = _CAM_URL_RE.sub(f'[image: {img_url}]', message).strip()
        params['message'] = clean_msg
        # Inject attachment with both url and raw base64 — OpenClaw picks whichever it supports
        params['attachments'] = [{
            'name': fname,
            'mimeType': 'image/jpeg',
            'url': img_url,
            'data': b64,
        }]
        log.info('Injected camera image %s (%d bytes) url=%s', fname, len(img_bytes), img_url)
    except Exception as e:
        log.error('Failed to inject camera image %s: %s', fpath, e)


# ── WebSocket proxy ───────────────────────────────────────────────────────────

async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    session_token = request.query.get('session', '')
    if not session_token or session_token not in sessions:
        log.warning('WS rejected — bad session token')
        return web.Response(status=401, text='Unauthorized')

    ws_browser = web.WebSocketResponse(heartbeat=30, max_msg_size=0)
    await ws_browser.prepare(request)
    log.info('WS session opened')

    try:
        openclaw_token = load_openclaw_token()
    except Exception as e:
        log.error('Cannot load OpenClaw token: %s', e)
        await ws_browser.close()
        return ws_browser

    try:
        async with aiohttp.ClientSession() as http_session:
            async with http_session.ws_connect(OPENCLAW_WS, heartbeat=30, max_msg_size=0,
                                                         headers={'Origin': 'https://srv1515969.hstgr.cloud'}) as ws_up:
                connected = False  # True once hello-ok received
                awaiting_chat = 0  # chat.send requests from THIS browser not yet answered
                _pending_input = {}  # id → user message text

                async def browser_to_upstream():
                    nonlocal connected, awaiting_chat, _pending_input
                    async for msg in ws_browser:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try: obj = json.loads(msg.data)
                            except: await ws_up.send_str(msg.data); continue
                            # Drop the browser's connect — proxy handles it via challenge
                            if obj.get('method') == 'connect':
                                log.info('Browser connect intercepted — waiting for challenge')
                                continue
                            # Buffer other messages until connected
                            if not connected:
                                log.info('Buffering msg until connected: %s', obj.get('method'))
                                continue
                            # Track chat.send so we know to forward the AI response
                            if obj.get('method') == 'chat.send':
                                awaiting_chat += 1
                                log.info('chat.send → awaiting_chat=%d', awaiting_chat)
                                # Inject camera image as base64 attachment if URL present
                                _inject_camera_image(obj)
                                # Store input text keyed by idempotency id for DB logging
                                _pending_input[obj.get('id', '')] = obj.get('params', {}).get('message', '')
                            s = json.dumps(obj)
                            log.info('→ upstream %s bytes method=%s', len(s), obj.get('method'))
                            await ws_up.send_str(s)
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                            await ws_up.close(); break

                async def upstream_to_browser():
                    nonlocal connected, awaiting_chat, _pending_input
                    async for msg in ws_up:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try: obj = json.loads(msg.data)
                            except:
                                await ws_browser.send_str(msg.data); continue

                            # Intercept challenge — sign and send connect
                            if obj.get('type') == 'event' and obj.get('event') == 'connect.challenge':
                                nonce        = obj['payload']['nonce']
                                signed_at_ms = int(time_module.time() * 1000)
                                scopes       = ['operator.read', 'operator.write', 'operator.admin']
                                sig = sign_device_auth(
                                    PRIVATE_KEY, DEVICE_ID, 'webchat-ui', 'webchat', 'operator',
                                    scopes, signed_at_ms, openclaw_token, nonce, platform='web'
                                )
                                connect_req = {
                                    'type': 'req', 'id': 'init', 'method': 'connect',
                                    'params': {
                                        'minProtocol': 3, 'maxProtocol': 3,
                                        'client': {'id': 'webchat-ui', 'version': '1.0.0', 'platform': 'web', 'mode': 'webchat'},
                                        'role': 'operator',
                                        'scopes': scopes,
                                        'auth': {'token': openclaw_token},
                                        'device': {
                                            'id': DEVICE_ID,
                                            'publicKey': PUBLIC_KEY,
                                            'signature': sig,
                                            'signedAt': signed_at_ms,
                                            'nonce': nonce,
                                        },
                                    }
                                }
                                log.info('Sending signed connect: device=%s', DEVICE_ID)
                                await ws_up.send_str(json.dumps(connect_req))
                                await ws_browser.send_str(msg.data)

                            # Device mismatch — send pair request
                            elif (obj.get('type') == 'res' and obj.get('id') == 'init'
                                  and not obj.get('ok')
                                  and obj.get('error', {}).get('details', {}).get('code') == 'DEVICE_AUTH_DEVICE_ID_MISMATCH'):
                                log.info('Device not paired — sending pair request')
                                pair_req = {
                                    'type': 'req', 'id': 'pair-req', 'method': 'node.pair.request',
                                    'params': {
                                        'deviceId': DEVICE_ID,
                                        'publicKey': PUBLIC_KEY,
                                        'platform': 'linux',
                                        'clientId': 'webchat-ui',
                                        'clientMode': 'webchat',
                                    }
                                }
                                await ws_up.send_str(json.dumps(pair_req))
                                await ws_browser.send_str(json.dumps({
                                    'type': 'event', 'event': 'jarvis.pairing',
                                    'payload': {'message': 'Pairing requested — approve on VPS with: openclaw gateway call device.pair.list'}
                                }))

                            # hello-ok — mark connected
                            elif obj.get('type') == 'res' and obj.get('id') == 'init' and obj.get('ok'):
                                connected = True
                                log.info('Connected to OpenClaw!')
                                await ws_browser.send_str(msg.data)

                            # Chat events — only forward to the browser that sent chat.send
                            elif obj.get('type') == 'event' and obj.get('event') == 'chat':
                                if awaiting_chat > 0:
                                    if obj.get('payload', {}).get('state') == 'final':
                                        awaiting_chat -= 1
                                        log.info('chat final → forwarded, awaiting_chat=%d', awaiting_chat)
                                        # Execute and strip embedded [TUYA:...] commands
                                        payload = obj.get('payload', {})
                                        msg_obj = payload.get('message', {})
                                        for block in (msg_obj.get('content') or []):
                                            if isinstance(block, dict) and block.get('type') == 'text' and block.get('text'):
                                                block['text'] = await _execute_tuya_commands_in_text(block['text'])
                                        if isinstance(msg_obj.get('text'), str):
                                            msg_obj['text'] = await _execute_tuya_commands_in_text(msg_obj['text'])
                                        # Log to DB
                                        try:
                                            log.info('PAYLOAD KEYS: %s', list(payload.keys()))
                                            log.info('MSG_OBJ KEYS: %s', list(msg_obj.keys()))
                                            req_id = payload.get('idempotencyKey', '')
                                            user_input = _pending_input.pop(req_id, None) or (next(iter(_pending_input.values()), None))
                                            if user_input: _pending_input.clear()
                                            output_text = ''
                                            for block in (msg_obj.get('content') or []):
                                                if isinstance(block, dict) and block.get('type') == 'text':
                                                    output_text += block.get('text', '')
                                            if not output_text:
                                                output_text = msg_obj.get('text', '')
                                            usage = payload.get('usage', {})
                                            in_tok  = usage.get('input_tokens') or usage.get('prompt_tokens')
                                            out_tok = usage.get('output_tokens') or usage.get('completion_tokens')
                                            # Claude pricing: ~$3/$15 per 1M tokens (Sonnet)
                                            cost = None
                                            if in_tok and out_tok:
                                                cost = round(in_tok * 3e-6 + out_tok * 15e-6, 6)
                                            db_log_query(user_input, output_text, in_tok, out_tok, cost)
                                        except Exception as e:
                                            log.error('DB log error: %s', e)
                                        await ws_browser.send_str(json.dumps(obj))
                                    else:
                                        await ws_browser.send_str(msg.data)
                                else:
                                    log.info('chat event dropped — not from this session')

                            else:
                                log.info('FROM OPENCLAW: %s', msg.data[:200])
                                # Intercept agent lifecycle errors and notify browser
                                if (obj.get('type') == 'event' and obj.get('event') == 'agent'):
                                    data = obj.get('payload', {}).get('data', {})
                                    if data.get('phase') == 'error':
                                        err_msg = data.get('error', '')
                                        if 'credit' in err_msg.lower() or 'balance' in err_msg.lower():
                                            err_msg = '⚠️ No credits — top up at console.anthropic.com'
                                        await ws_browser.send_str(json.dumps({
                                            'type': 'event', 'event': 'jarvis.error',
                                            'payload': {'message': err_msg}
                                        }))
                                await ws_browser.send_str(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                            await ws_browser.close(); break

                await asyncio.gather(browser_to_upstream(), upstream_to_browser(), return_exceptions=True)
    except Exception as e:
        log.error('Proxy error: %s', e)

    log.info('WS session closed')
    return ws_browser


# ── HTTP: GET /db/queries ─────────────────────────────────────────────────────

async def handle_db_queries(request: web.Request) -> web.Response:
    session_token = request.query.get('session', '')
    if not session_token or session_token not in sessions:
        return web.json_response({'error': 'Unauthorized'}, status=401)
    limit  = min(int(request.query.get('limit', 100)), 1000)
    offset = int(request.query.get('offset', 0))
    try:
        def _read():
            con = sqlite3.connect(DB_FILE)
            con.row_factory = sqlite3.Row
            rows = con.execute(
                'SELECT * FROM queries ORDER BY id DESC LIMIT ? OFFSET ?', (limit, offset)
            ).fetchall()
            total = con.execute('SELECT COUNT(*) FROM queries').fetchone()[0]
            con.close()
            return total, [dict(r) for r in rows]
        loop = asyncio.get_event_loop()
        total, rows = await loop.run_in_executor(None, _read)
        return web.json_response({'total': total, 'rows': rows})
    except Exception as e:
        return web.json_response({'error': str(e)}, status=500)


# ── App ───────────────────────────────────────────────────────────────────────

app = web.Application()
app.router.add_post('/login',                handle_login)
app.router.add_get('/config',               handle_config)
app.router.add_post('/upload-image',        handle_upload)
app.router.add_get('/ws',                   handle_ws)
app.router.add_get('/tuya/devices',            handle_tuya_devices)
app.router.add_get('/tuya/status/{device_id}', handle_tuya_status)
app.router.add_post('/tuya/control',           handle_tuya_control)
app.router.add_get('/db/queries',              handle_db_queries)

if __name__ == '__main__':
    log.info('JARVIS proxy starting on 127.0.0.1:%d', PORT)
    web.run_app(app, host='127.0.0.1', port=PORT, access_log=None)
