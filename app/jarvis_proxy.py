#!/usr/bin/env python3
"""
JARVIS bridge — sits between the browser (jarvis.html) and Claude Code.

- Serves jarvis.html, handles login, issues expiring session tokens.
- Speaks the small slice of the old OpenClaw WebSocket protocol the page uses
  (connect.challenge -> connect -> hello-ok, chat.send -> chat final event),
  so jarvis.html works unchanged.
- Answers each chat.send by running Claude Code headless:
      claude -p --resume <session> --input-format stream-json --output-format stream-json
  inside the agent workspace (AGENT_DIR), whose CLAUDE.md is Jarvis's persona and whose
  .claude/settings.json is the tool allowlist. --permission-mode dontAsk denies anything
  not on that allowlist.
- One shared conversation: the Claude session id is kept in DATA_DIR/claude-session.json,
  so the same conversation can be opened in tmux with `jarvis-claude`.
- Logs every exchange (with real token usage and cost) to SQLite and to logs/chat.log.

Requires: pip install aiohttp
"""

import aiohttp, asyncio, base64, glob, hashlib, json, logging, os, re, secrets, sqlite3, sys, time, uuid
from aiohttp import web
from xml.sax.saxutils import escape as xml_escape

try:
    import edge_tts  # Microsoft Edge neural voices: free, no key (unofficial service)
except ImportError:  # pragma: no cover - the image installs it
    edge_tts = None
import hebrew_text

# ── Settings (env) ────────────────────────────────────────────────────────────

DATA_DIR    = os.environ.get('JARVIS_DATA', '/data')
AGENT_DIR   = os.environ.get('JARVIS_AGENT_DIR', '/agent')
HTML_FILE   = os.environ.get('JARVIS_HTML', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'jarvis.html'))
HOST        = os.environ.get('JARVIS_HOST', '0.0.0.0')
PORT        = int(os.environ.get('JARVIS_PORT', '18788'))
CLAUDE_BIN  = os.environ.get('CLAUDE_BIN', 'claude')
CLAUDE_MODEL = os.environ.get('JARVIS_MODEL', '').strip()
CLAUDE_TIMEOUT = int(os.environ.get('JARVIS_TIMEOUT', '600'))
# Keep the claude process running between messages (saves the CLI start, ~1-3 s per message).
CLAUDE_KEEPALIVE = os.environ.get('JARVIS_CLAUDE_KEEPALIVE', '1') != '0'
# After this long without a message, the process is replaced by a fresh one in the background.
CLAUDE_IDLE_SEC = int(os.environ.get('JARVIS_CLAUDE_IDLE_SEC', '1800'))
WARM_SETTLE_SEC = float(os.environ.get('JARVIS_CLAUDE_SETTLE_SEC', '15'))
# Send the reply to the page word by word while Claude writes it, so speech starts after the
# first sentence instead of after the whole reply (0 = send it only when complete).
CLAUDE_STREAM = os.environ.get('JARVIS_STREAM', '1') != '0'
TELEGRAM_URL = os.environ.get('JARVIS_TELEGRAM_URL', 'https://api.telegram.org').rstrip('/')
# Two-way Telegram: messages from the owner's chat (the chat id saved with
# ./scripts/jarvis.sh telegram) are answered like messages from the page; voice messages are
# transcribed with Azure Speech. 0 = Telegram only receives notifications.
TELEGRAM_CHAT = os.environ.get('JARVIS_TELEGRAM_CHAT', '1') != '0'
# Answer a voice message with a voice message too ('voice'), every message ('always') or never.
TELEGRAM_VOICE_REPLY = os.environ.get('JARVIS_TELEGRAM_VOICE_REPLY', 'voice').strip().lower()
AZURE_STT_URL = os.environ.get('JARVIS_AZURE_STT_URL', 'https://{region}.stt.speech.microsoft.com').rstrip('/')
# Languages tried, in order, for a voice message (the first that is understood wins).
STT_LANGS = [x.strip() for x in os.environ.get('JARVIS_STT_LANGS', 'he-IL,en-US').split(',') if x.strip()]
# Azure's free tier includes 5 hours of speech recognition a month.
AZURE_STT_MONTHLY_SEC = int(os.environ.get('JARVIS_AZURE_STT_MONTHLY_SEC', '18000'))
SCHEDULE_TICK_SEC = float(os.environ.get('JARVIS_SCHEDULE_TICK_SEC', '15'))
SESSION_TTL = int(os.environ.get('JARVIS_SESSION_TTL_DAYS', '30')) * 86400
UPLOAD_RETENTION = int(os.environ.get('JARVIS_UPLOAD_RETENTION_DAYS', '7')) * 86400
COOKIE_SECURE = os.environ.get('JARVIS_COOKIE_SECURE', '1') != '0'
ELEVENLABS_URL = os.environ.get('JARVIS_ELEVENLABS_URL', 'https://api.elevenlabs.io').rstrip('/')
# eleven_turbo_v2 (what the page asks for) is English-only. Hebrew text goes to a multilingual model.
TTS_MODEL_HE = os.environ.get('JARVIS_TTS_MODEL_HE', 'eleven_v3').strip()
TTS_MODEL_EN = os.environ.get('JARVIS_TTS_MODEL_EN', '').strip()  # empty = keep the page's choice
# Which engine speaks each language:
#   azure      — Azure Speech, Microsoft's official service (key in apikeys.json; free tier F0)
#   edge       — the same Microsoft neural voices through edge-tts (free, no key, unofficial,
#                and from this VPS often 5-15 s slow)
#   elevenlabs — ElevenLabs (key in apikeys.json; uses credits)
#   auto       — azure if its key is configured, otherwise edge
TTS_HE_ENGINE = os.environ.get('JARVIS_TTS_HE', 'auto').strip().lower()
TTS_EN_ENGINE = os.environ.get('JARVIS_TTS_EN', 'elevenlabs').strip().lower()
# If the chosen engine fails (no key, out of credits, down): 'auto' tries azure, then edge;
# 'none' stays silent.
TTS_FALLBACK = os.environ.get('JARVIS_TTS_FALLBACK', 'auto').strip().lower()
AZURE_TTS_URL = os.environ.get('JARVIS_AZURE_TTS_URL', 'https://{region}.tts.speech.microsoft.com').rstrip('/')
EDGE_VOICE_HE = os.environ.get('JARVIS_EDGE_VOICE_HE', 'he-IL-AvriNeural').strip()
EDGE_VOICE_EN = os.environ.get('JARVIS_EDGE_VOICE_EN', 'en-GB-RyanNeural').strip()
EDGE_RATE = os.environ.get('JARVIS_EDGE_RATE', '+0%').strip()
# The free Edge service answers most requests in under a second but sometimes stalls for 5-10 s.
# If a request has not finished after this many seconds, an identical one is started and
# whichever finishes first wins (0 = off).
EDGE_HEDGE_SEC = float(os.environ.get('JARVIS_EDGE_HEDGE_SEC', '1.5'))
# Azure's free tier (F0) gives 500k characters a month. The bridge counts what it sends, warns at
# 80% and 95%, and stops asking Azure once the count reaches the limit (Edge speaks instead).
# 0 = don't count against a limit.
AZURE_MONTHLY_CHARS = int(os.environ.get('JARVIS_AZURE_MONTHLY_CHARS', '500000'))
ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(HTML_FILE)), 'icons')
FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(HTML_FILE)), 'fonts')

AUTH_FILE     = os.path.join(DATA_DIR, 'jarvis-auth.json')
SESSIONS_FILE = os.path.join(DATA_DIR, 'sessions.json')
CLAUDE_SESSION_FILE = os.path.join(DATA_DIR, 'claude-session.json')
APIKEYS_FILE  = os.path.join(DATA_DIR, 'apikeys.json')
USAGE_FILE    = os.path.join(DATA_DIR, 'tts-usage.json')
OUTBOX_FILE   = os.path.join(DATA_DIR, 'outbox.json')
TELEGRAM_STATE_FILE = os.path.join(DATA_DIR, 'telegram-state.json')
DB_FILE       = os.path.join(DATA_DIR, 'jarvis.db')
UPLOAD_DIR    = os.path.join(DATA_DIR, 'uploads')
LOG_DIR       = os.path.join(DATA_DIR, 'logs')
CHAT_LOG      = os.path.join(LOG_DIR, 'chat.log')
UPLOAD_MAX_BYTES = 2 * 1024 * 1024

COOKIE_NAME = 'jarvis_session'
LOGIN_MAX_FAILS = 5
LOGIN_WINDOW = 15 * 60

for d in (DATA_DIR, UPLOAD_DIR, LOG_DIR):
    os.makedirs(d, exist_ok=True)

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('jarvis')

sys.path.insert(0, os.path.join(AGENT_DIR, 'tools'))
try:
    import tuya  # agent/tools/tuya.py
except Exception as e:  # pragma: no cover
    tuya = None
    log.warning('Tuya module unavailable: %s', e)
try:
    import schedule  # agent/tools/schedule.py
except Exception as e:  # pragma: no cover
    schedule = None
    log.warning('Scheduler unavailable: %s', e)


# ── Small helpers ─────────────────────────────────────────────────────────────

def _read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write_json_private(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(obj, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def chat_log(line):
    ts = time.strftime('%H:%M:%S')
    try:
        with open(CHAT_LOG, 'a', encoding='utf-8') as f:
            f.write(f'[{ts}] {line}\n')
    except OSError:
        pass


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


def _db_write(user_input, jarvis_output, input_tokens, output_tokens, cost_usd):
    ts = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())
    total = (input_tokens or 0) + (output_tokens or 0) or None
    con = sqlite3.connect(DB_FILE)
    con.execute(
        'INSERT INTO queries (ts, user_input, jarvis_output, input_tokens, output_tokens, total_tokens, cost_usd) '
        'VALUES (?,?,?,?,?,?,?)',
        (ts, user_input, jarvis_output, input_tokens, output_tokens, total, cost_usd))
    con.commit()
    con.close()


async def db_log_query(*args):
    try:
        await asyncio.get_running_loop().run_in_executor(None, _db_write, *args)
    except Exception as e:
        log.error('DB write failed: %s', e)


# ── Auth: passwords, sessions, rate limiting ─────────────────────────────────

LEGACY_SALT = b'jarvis-proxy-v1'  # hashes created by the old OpenClaw proxy


def hash_password(password, iterations=200_000):
    salt = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, iterations).hex()
    return f'pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${h}'


def verify_password(password, stored):
    if not stored:
        return False
    if stored.startswith('pbkdf2_sha256$'):
        try:
            _, iters, salt_b64, h = stored.split('$')
            calc = hashlib.pbkdf2_hmac('sha256', password.encode(), base64.b64decode(salt_b64), int(iters)).hex()
        except ValueError:
            return False
        return secrets.compare_digest(calc, h)
    # Legacy format: hex digest with fixed salt, 100k iterations
    calc = hashlib.pbkdf2_hmac('sha256', password.encode(), LEGACY_SALT, 100_000).hex()
    return secrets.compare_digest(calc, stored)


def _load_sessions():
    raw = _read_json(SESSIONS_FILE, {})
    now = time.time()
    return {t: exp for t, exp in raw.items() if exp > now} if isinstance(raw, dict) else {}


sessions = _load_sessions()
login_failures = {}  # ip -> [timestamps]


def session_valid(token):
    if not token:
        return False
    exp = sessions.get(token)
    if exp is None:
        return False
    if exp < time.time():
        sessions.pop(token, None)
        _write_json_private(SESSIONS_FILE, sessions)
        return False
    return True


def request_token(request):
    return request.cookies.get(COOKIE_NAME) or request.query.get('session', '')


def authorized(request):
    return session_valid(request_token(request))


def unauthorized():
    return web.json_response({'error': 'Unauthorized'}, status=401)


def client_ip(request):
    return request.headers.get('X-Real-IP') or request.remote or '?'


def too_many_failures(ip):
    now = time.time()
    fails = [t for t in login_failures.get(ip, []) if now - t < LOGIN_WINDOW]
    login_failures[ip] = fails
    return len(fails) >= LOGIN_MAX_FAILS


# ── Claude Code runner ────────────────────────────────────────────────────────

PERSONA_FILE     = os.path.join(AGENT_DIR, 'JARVIS.md')
PERMISSIONS_FILE = os.path.join(AGENT_DIR, 'permissions.json')
MEMORY_DIR       = os.environ.get('JARVIS_MEMORY_DIR', os.path.join(AGENT_DIR, 'memory'))
NOTES_FILE       = os.path.join(MEMORY_DIR, 'notes.md')
JOURNAL_DIR      = os.path.join(MEMORY_DIR, 'journal')
BRAIN_DIR        = os.environ.get('JARVIS_BRAIN_DIR', os.path.join(AGENT_DIR, 'brain'))
BRAIN_WRITE      = os.environ.get('JARVIS_BRAIN_WRITE', '0') == '1'   # may Jarvis drop items in brain-inbox/
PROMPT_FILE      = os.path.join(DATA_DIR, 'system-prompt.md')         # JARVIS.md + notes, built per process
JOURNAL_DAYS     = int(os.environ.get('JARVIS_JOURNAL_DAYS', '3'))    # days back to fill in if missing
NOTES_MAX, BRAIN_OVERVIEW_MAX = 8000, 7000

BRAIN_WRITE_PROMPT = '''
## Saving to the Second Brain (enabled by the owner)

When the owner asks you to save something in the Second Brain ("שמור במוח השני"), write it as a
new file `brain-inbox/YYYY-MM-DD-HHMM-<short-ascii-slug>.md` (check the time with
`python3 tools/schedule.py now`): a first line `# <Hebrew title>`, then the content in the owner's
words (a link, a fact, an idea), nothing invented. The Second Brain picks it up within minutes and
files it in the wiki itself; confirm in one sentence that it was sent. Never write anywhere else in
the Second Brain, and never edit or delete files in `brain-inbox/`.
'''


def _read_capped(path, limit):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read().strip()
    except OSError:
        return ''
    return text if len(text) <= limit else text[:limit] + '\n… (cut; read the file for the rest)'


def build_system_prompt():
    """JARVIS.md, plus what Jarvis should know at the start of every conversation."""
    parts = [_read_capped(PERSONA_FILE, 100_000)]
    notes = _read_capped(NOTES_FILE, NOTES_MAX)
    if notes:
        parts.append('## Your notes (memory/notes.md, as they were when this conversation started)\n\n' + notes)
    overview = _read_capped(os.path.join(BRAIN_DIR, 'overview.md'), BRAIN_OVERVIEW_MAX)
    if overview:
        parts.append('## The Second Brain at a glance (brain/overview.md)\n\n' + overview)
    if BRAIN_WRITE:
        parts.append(BRAIN_WRITE_PROMPT.strip())
    tmp = PROMPT_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('\n\n'.join(p for p in parts if p) + '\n')
    os.replace(tmp, PROMPT_FILE)
    return PROMPT_FILE


def agent_policy_args():
    """Persona + tool allowlist as CLI flags.

    Passed on the command line on purpose: Claude Code ignores permission rules in a
    workspace's .claude/settings.json until that folder has been trusted interactively.
    Re-read on every call so edits apply without a restart.
    """
    args = []
    if os.path.exists(PERSONA_FILE):
        try:
            args += ['--append-system-prompt-file', build_system_prompt()]
        except OSError as e:
            log.warning('Could not build the system prompt (%s); using JARVIS.md alone', e)
            args += ['--append-system-prompt-file', PERSONA_FILE]
    perms = _read_json(PERMISSIONS_FILE, {})
    allow = list(perms.get('allow') or [])
    if BRAIN_WRITE:
        allow.append('Write(brain-inbox/**)')
    if allow:
        args += ['--allowedTools', *allow]
    if perms.get('deny'):
        args += ['--disallowedTools', *perms['deny']]
    return args


class ClaudeAgent:
    """One shared conversation with Claude Code, one turn at a time.

    The `claude` process is kept running between messages (stream-json on stdin stays open),
    and one is started ahead of time, so a message does not wait for the CLI to boot
    (about 1-3 s). The process is replaced when the persona, the tool allowlist or the model
    changes, after a failed or timed-out turn, on /new, and after JARVIS_CLAUDE_IDLE_SEC
    without messages (it is started again in the background).
    """

    def __init__(self):
        self.lock = asyncio.Lock()
        self.session_id = _read_json(CLAUDE_SESSION_FILE, {}).get('session_id')
        self.proc = None
        self.proc_sig = None
        self.proc_resumed = False   # started with --resume (a failure may mean a bad session)
        self.proc_turns = 0
        self.stderr_tail = b''
        self.idle_task = None
        self.transcript_mtime = None  # after our last turn; a later change was made elsewhere

    def _save_session(self, sid):
        self.session_id = sid
        _write_json_private(CLAUDE_SESSION_FILE, {'session_id': sid, 'updated': int(time.time())})

    def reset(self):
        self.session_id = None
        try:
            os.remove(CLAUDE_SESSION_FILE)
        except FileNotFoundError:
            pass

    def _cmd(self, resume):
        cmd = [CLAUDE_BIN, '-p',
               '--input-format', 'stream-json',
               '--output-format', 'stream-json', '--verbose',
               '--permission-mode', 'dontAsk']
        cmd += agent_policy_args()
        if CLAUDE_MODEL:
            cmd += ['--model', CLAUDE_MODEL]
        if CLAUDE_STREAM:
            cmd += ['--include-partial-messages']
        if resume and self.session_id:
            cmd += ['--resume', self.session_id]
        return cmd

    @staticmethod
    def _policy_sig():
        """Changes when anything the command line is built from changes."""
        parts = [CLAUDE_MODEL]
        for f in (PERSONA_FILE, PERMISSIONS_FILE):
            try:
                st = os.stat(f)
                parts.append(f'{st.st_mtime_ns}:{st.st_size}')
            except FileNotFoundError:
                parts.append('-')
        return '|'.join(parts)

    def _transcript_mtime(self):
        """Modification time of the conversation's transcript, or None."""
        if not self.session_id or not re.fullmatch(r'[0-9A-Za-z-]{8,64}', self.session_id):
            return None
        base = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')
        for f in glob.glob(os.path.join(base, 'projects', '*', self.session_id + '.jsonl')):
            try:
                return os.stat(f).st_mtime_ns
            except OSError:
                pass
        return None

    def _stale(self):
        """True if the running process can't take the next message as it is."""
        stored = _read_json(CLAUDE_SESSION_FILE, {}).get('session_id')
        if stored != self.session_id:
            # Changed outside the bridge (`./scripts/jarvis.sh new-chat` deletes the file).
            log.info('Conversation changed on disk (%s -> %s)', self.session_id, stored)
            self.session_id = stored
            return True
        if not CLAUDE_KEEPALIVE or not self._alive() or self.proc_sig != self._policy_sig():
            return True
        # Someone continued the conversation elsewhere (tmux window 2, jarvis-claude): the
        # running process doesn't have those turns, a resumed one will.
        return self.transcript_mtime is not None and self._transcript_mtime() != self.transcript_mtime

    def _alive(self):
        return self.proc is not None and self.proc.returncode is None

    async def _drain_stderr(self, proc):
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    return
                self.stderr_tail = (self.stderr_tail + chunk)[-4000:]
        except Exception:  # pragma: no cover
            pass

    async def _start(self, resume=True):
        await self._stop()
        cmd = self._cmd(resume)
        log.info('Starting Claude: %s', ' '.join(cmd))
        self.stderr_tail = b''
        self.proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=AGENT_DIR,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024)
        self.proc_sig = self._policy_sig()
        self.proc_resumed = bool(resume and self.session_id)
        self.proc_turns = 0
        self.transcript_mtime = None  # set after the first turn, or once a warmed process settles
        asyncio.create_task(self._drain_stderr(self.proc))

    async def _stop(self):
        proc, self.proc = self.proc, None
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5)
        except (asyncio.TimeoutError, Exception):
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    def _arm_idle(self):
        if self.idle_task:
            self.idle_task.cancel()
        if CLAUDE_IDLE_SEC > 0:
            self.idle_task = asyncio.create_task(self._idle_recycle())

    async def _idle_recycle(self):
        await asyncio.sleep(CLAUDE_IDLE_SEC)
        async with self.lock:
            if self._alive() and self.proc_turns:
                log.info('Claude idle for %ds - starting a fresh process', CLAUDE_IDLE_SEC)
                await self._warm_locked()

    async def _warm_locked(self):
        try:
            await self._start(resume=True)
        except Exception as e:
            log.error('Could not start Claude ahead of time: %s', e)
            self.proc = None
            return
        asyncio.create_task(self._note_settled(self.proc))

    async def _note_settled(self, proc):
        # A resumed process writes to the transcript while it starts. Once it has settled,
        # remember the time, so a turn typed elsewhere before the next message is noticed.
        await asyncio.sleep(WARM_SETTLE_SEC)
        if self.proc is proc and self.proc_turns == 0 and not self.lock.locked():
            self.transcript_mtime = self._transcript_mtime()

    async def warm(self):
        """Start a process ahead of the first message (called at bridge startup and after /new)."""
        if not CLAUDE_KEEPALIVE:
            return
        async with self.lock:
            if not self._alive():
                await self._warm_locked()

    async def new_conversation(self):
        async with self.lock:
            self.reset()
            await self._stop()
            if CLAUDE_KEEPALIVE:
                await self._warm_locked()

    async def ask(self, text, images=(), on_progress=None, on_delta=None):
        async with self.lock:
            res = await self._turn(text, images, on_progress, on_delta)
            if res.get('error') and res.get('resumed') and not res.get('got_result'):
                # Stored session could not be resumed (deleted, corrupted) - start fresh once.
                log.warning('Resume failed (%s) - starting a new conversation', res['error'])
                self.reset()
                await self._stop()
                res = await self._turn(text, images, on_progress, on_delta)
            if CLAUDE_KEEPALIVE:
                self._arm_idle()
            return res

    async def _turn(self, text, images, on_progress, on_delta=None):
        if self._stale():
            await self._start(resume=True)
        proc = self.proc
        resumed = self.proc_resumed and self.proc_turns == 0
        reused = self.proc_turns > 0

        content = [{'type': 'image', 'source': {'type': 'base64', 'media_type': mt, 'data': b64}}
                   for mt, b64 in images]
        content.append({'type': 'text', 'text': text})
        line = json.dumps({'type': 'user', 'message': {'role': 'user', 'content': content}}) + '\n'

        out = {'text': '', 'usage': {}, 'cost': None, 'error': None, 'got_result': False,
               'devices_changed': False, 'resumed': resumed}
        texts = []
        started = time.monotonic()
        text_block = 0   # counts text blocks across the turn (text, tool call, text, ...)

        async def consume():
            nonlocal text_block
            async for raw in proc.stdout:
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                t = ev.get('type')
                if ev.get('session_id') and t in ('system', 'result'):
                    self._save_session(ev['session_id'])
                if t == 'stream_event':
                    se = ev.get('event') or {}
                    if se.get('type') == 'content_block_start' and \
                            (se.get('content_block') or {}).get('type') == 'text':
                        text_block += 1
                    elif se.get('type') == 'content_block_delta' and \
                            (se.get('delta') or {}).get('type') == 'text_delta' and on_delta:
                        await on_delta(se['delta'].get('text') or '', text_block)
                    continue
                if t == 'assistant':
                    for block in ev.get('message', {}).get('content', []) or []:
                        if block.get('type') == 'text' and block.get('text'):
                            texts.append(block['text'])
                        elif block.get('type') == 'tool_use':
                            desc = _describe_tool(block)
                            chat_log(f'  \u2699 {desc}')
                            if _is_device_change(block):
                                out['devices_changed'] = True
                            if on_progress:
                                await on_progress(desc, _tool_label(block))
                elif t == 'result':
                    out['got_result'] = True
                    out['usage'] = ev.get('usage') or {}
                    out['cost'] = ev.get('total_cost_usd')
                    if ev.get('is_error') or ev.get('subtype') != 'success':
                        out['error'] = ev.get('result') or ev.get('subtype') or 'Claude Code error'
                    else:
                        out['text'] = (ev.get('result') or '').strip() or (texts[-1].strip() if texts else '')
                    return

        try:
            proc.stdin.write(line.encode())
            await proc.stdin.drain()
            if not CLAUDE_KEEPALIVE:
                proc.stdin.close()
            await asyncio.wait_for(consume(), timeout=CLAUDE_TIMEOUT)
        except asyncio.TimeoutError:
            out['error'] = f'Timed out after {CLAUDE_TIMEOUT}s'
        except (BrokenPipeError, ConnectionResetError) as e:
            out['error'] = f'Claude Code process closed ({e.__class__.__name__})'
        except Exception as e:  # a bug here must not leave the page waiting
            log.exception('Turn failed')
            out['error'] = f'Bridge error: {e.__class__.__name__}'
        self.proc_turns += 1
        self.transcript_mtime = self._transcript_mtime()

        if not out['got_result'] or out['error'] or not CLAUDE_KEEPALIVE:
            # Unknown state (timeout, crash) or one-shot mode: this process is done.
            if not out['got_result'] and proc.returncode is None:
                proc.kill()
            await self._stop()
            if not out['got_result'] and not out['error']:
                await asyncio.sleep(0.2)  # let the stderr drain catch up
                out['error'] = self.stderr_tail.decode(errors='replace').strip()[-500:] \
                    or f'Claude Code exited with code {proc.returncode}'
        if out['error']:
            log.error('Claude error: %s | stderr: %s', out['error'],
                      self.stderr_tail.decode(errors='replace').strip()[-500:])
        else:
            log.info('Claude turn in %.1fs (%s process)', time.monotonic() - started,
                     'reused' if reused else 'fresh')
        return out


def _describe_tool(block):
    name = block.get('name', '?')
    inp = block.get('input') or {}
    detail = inp.get('command') or inp.get('query') or inp.get('url') or inp.get('file_path') or inp.get('pattern') or ''
    return f'{name} {str(detail)[:120]}'.strip()


def _bash_command(block):
    return str((block.get('input') or {}).get('command', '')) if block.get('name') == 'Bash' else ''


def _is_device_change(block):
    return 'tools/tuya.py set' in _bash_command(block)


def _tool_label(block):
    """Short, human status line for the page's typing indicator."""
    name, cmd = block.get('name', ''), _bash_command(block)
    if name == 'WebSearch':
        return 'Searching the web…'
    if name == 'WebFetch':
        return 'Reading a web page…'
    if 'tools/tuya.py set' in cmd:
        return 'Controlling your devices…'
    if 'tools/tuya.py' in cmd:
        return 'Checking your devices…'
    if 'tools/brain.py' in cmd or (name == 'Read' and '/brain/' in '/' + str((block.get('input') or {}).get('file_path', ''))):
        return 'Checking your Second Brain…'
    if name == 'Write' and 'brain-inbox/' in str((block.get('input') or {}).get('file_path', '')):
        return 'Saving to your Second Brain…'
    if name in ('Write', 'Edit'):
        return 'Saving a note…'
    if name in ('Read', 'Glob', 'Grep'):
        return 'Checking my notes…'
    return 'Working on it…'


def friendly_error(err):
    low = (err or '').lower()
    if any(k in low for k in ('/login', 'not logged in', 'invalid api key', 'oauth', 'authentication', 'unauthorized')):
        return 'Claude Code is not logged in. On the server run: ./scripts/jarvis.sh login'
    if 'limit' in low and ('usage' in low or 'rate' in low or 'reached' in low):
        return f'Claude usage limit reached: {err}'
    return f'Claude error: {err}'


agent = ClaudeAgent()


# ── Camera images ─────────────────────────────────────────────────────────────

_CAM_RE = re.compile(r'\[Camera image: (\S+?)\]')
_UPLOAD_NAME_RE = re.compile(r'^[0-9a-f]{32}\.(jpg|png)$')


def extract_images(message):
    """Pull [Camera image: ...] tags out of the text; return (clean_text, [(media_type, b64)])."""
    images = []
    for ref in _CAM_RE.findall(message):
        fname = ref.rstrip('/').split('/')[-1]
        if not _UPLOAD_NAME_RE.match(fname):
            log.warning('Ignoring unexpected image reference: %s', ref)
            continue
        try:
            with open(os.path.join(UPLOAD_DIR, fname), 'rb') as f:
                data = f.read()
        except OSError as e:
            log.error('Cannot read upload %s: %s', fname, e)
            continue
        mt = 'image/png' if fname.endswith('.png') else 'image/jpeg'
        images.append((mt, base64.b64encode(data).decode()))
    clean = _CAM_RE.sub('', message).strip()
    if images:
        clean += '\n\n(A camera snapshot from my device is attached.)'
    return clean, images


def prune_uploads():
    cutoff = time.time() - UPLOAD_RETENTION
    for name in os.listdir(UPLOAD_DIR):
        p = os.path.join(UPLOAD_DIR, name)
        try:
            if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


# ── HTTP handlers ─────────────────────────────────────────────────────────────

async def handle_health(request):
    return web.json_response({'ok': True})


def _page_version():
    """Changes whenever jarvis.html changes (i.e. with a deploy)."""
    try:
        with open(HTML_FILE, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()[:12]
    except OSError:
        return 'unknown'


PAGE_VERSION = _page_version()


async def handle_page(request):
    # The page knows its own version and compares it with the one in hello-ok: an open page
    # (or the home-screen app, which stays alive in the background) reloads itself after a deploy.
    with open(HTML_FILE, encoding='utf-8') as f:
        html = f.read().replace('__JARVIS_VERSION__', PAGE_VERSION)
    return web.Response(text=html, content_type='text/html', charset='utf-8',
                        headers={'Cache-Control': 'no-cache, no-store, must-revalidate'})


async def handle_session(request):
    """Lets the page (or the home-screen app, which starts with empty sessionStorage) pick up
    the login from its 30-day HttpOnly cookie instead of asking for the password again."""
    token = request.cookies.get(COOKIE_NAME, '')
    if not session_valid(token):
        return unauthorized()
    return web.json_response({'token': token})


MANIFEST = {
    'name': 'J.A.R.V.I.S', 'short_name': 'JARVIS', 'id': '/jarvis', 'start_url': '/jarvis',
    'scope': '/jarvis', 'display': 'standalone', 'orientation': 'any',
    'background_color': '#050810', 'theme_color': '#050810',
    'icons': [
        {'src': '/jarvis-api/icons/icon-192.png', 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
        {'src': '/jarvis-api/icons/icon-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
        {'src': '/jarvis-api/icons/icon-maskable-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
    ],
}


async def handle_manifest(request):
    return web.json_response(MANIFEST, content_type='application/manifest+json',
                             headers={'Cache-Control': 'max-age=3600'})


async def handle_icon(request):
    name = request.match_info['name']
    if not re.fullmatch(r'icon-[a-z0-9-]+\.png', name):
        raise web.HTTPNotFound()
    path = os.path.join(ICON_DIR, name)
    if not os.path.isfile(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={'Cache-Control': 'max-age=86400'})


async def handle_font(request):
    name = request.match_info['name']
    if not re.fullmatch(r'[a-z0-9-]+\.woff2', name):
        raise web.HTTPNotFound()
    path = os.path.join(FONT_DIR, name)
    if not os.path.isfile(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={'Cache-Control': 'max-age=604800', 'Content-Type': 'font/woff2'})


async def handle_login(request):
    ip = client_ip(request)
    if too_many_failures(ip):
        log.warning('Login rate-limited for %s', ip)
        return web.json_response({'error': 'Too many attempts — try again later'}, status=429)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({'error': 'Invalid JSON'}, status=400)
    auth = _read_json(AUTH_FILE, None)
    if not auth:
        return web.json_response({'error': 'Server not configured (run: ./scripts/jarvis.sh passwd)'}, status=500)
    username, password = data.get('username', ''), data.get('password', '')
    ok_user = secrets.compare_digest(str(username), str(auth.get('username', '')))
    if ok_user and verify_password(password, auth.get('pass_hash', '')):
        token = secrets.token_urlsafe(32)
        sessions[token] = time.time() + SESSION_TTL
        _write_json_private(SESSIONS_FILE, sessions)
        login_failures.pop(ip, None)
        log.info('Login OK for %s from %s', username, ip)
        resp = web.json_response({'token': token})
        resp.set_cookie(COOKIE_NAME, token, max_age=SESSION_TTL, httponly=True,
                        secure=COOKIE_SECURE, samesite='Strict', path='/')
        return resp
    login_failures.setdefault(ip, []).append(time.time())
    log.warning('Login failed for %r from %s', username, ip)
    await asyncio.sleep(1)  # slow down guessing
    return web.json_response({'error': 'Invalid credentials'}, status=401)


async def handle_logout(request):
    token = request_token(request)
    if sessions.pop(token, None) is not None:
        _write_json_private(SESSIONS_FILE, sessions)
    resp = web.json_response({'ok': True})
    resp.del_cookie(COOKIE_NAME, path='/')
    return resp


async def handle_config(request):
    if not authorized(request):
        return unauthorized()
    keys = _read_json(APIKEYS_FILE, None)
    if keys is None:
        return web.json_response({'error': 'apikeys.json not found'}, status=500)
    # The ElevenLabs key itself never leaves the server: the page calls /tts instead.
    return web.json_response({
        'tts_available':    _tts_any_available(),
        'elevenlabs_voice': keys.get('elevenlabs_voice', 'pNInz6obpgDQGcFmaJgB'),
        'azure_usage': ({'month': azure_usage()['month'], 'chars': azure_usage()['azure_chars'],
                         'limit': AZURE_MONTHLY_CHARS, 'stt_seconds': azure_usage()['stt_seconds'],
                         'stt_limit': AZURE_STT_MONTHLY_SEC} if _azure_keys()[0] else None),
    })


_VOICE_ID_RE = re.compile(r'^[A-Za-z0-9]{1,64}$')
_MODEL_ID_RE = re.compile(r'^[a-z0-9_]{1,64}$')
TTS_MAX_CHARS = 5000
_HEBREW_RE = re.compile(r'[\u0590-\u05FF]')


def _usage_month():
    return time.strftime('%Y-%m', time.gmtime())


def azure_usage():
    d = _read_json(USAGE_FILE, {})
    if d.get('month') != _usage_month():
        d = {'month': _usage_month(), 'azure_chars': 0, 'warned': 0}
    d.setdefault('stt_seconds', 0)
    return d


def _azure_over_limit():
    return AZURE_MONTHLY_CHARS > 0 and azure_usage()['azure_chars'] >= AZURE_MONTHLY_CHARS


async def _count_azure(chars):
    d = azure_usage()
    d['azure_chars'] += chars
    pct = 100 * d['azure_chars'] / AZURE_MONTHLY_CHARS if AZURE_MONTHLY_CHARS > 0 else 0
    level = max([t for t in (80, 95, 100) if pct >= t], default=0)
    warn = level > d.get('warned', 0)
    if warn:
        d['warned'] = level
    _write_json_private(USAGE_FILE, d)
    if warn:
        msg = (f"Azure voice: {d['azure_chars']:,} of {AZURE_MONTHLY_CHARS:,} free characters used this month ({level}%)."
               + (' Switching to the slower free voice until next month.' if level >= 100 else ''))
        log.warning(msg)
        await notify_owner(msg, kind='notice')


def _azure_keys():
    keys = _read_json(APIKEYS_FILE, {}) or {}
    key, region = str(keys.get('azure_speech_key', '')).strip(), str(keys.get('azure_speech_region', '')).strip()
    return (key, region) if key and re.fullmatch(r'[a-z0-9]{2,40}', region) else (None, None)


def _engine_available(engine):
    if engine == 'azure':
        return _azure_keys()[0] is not None and not _azure_over_limit()
    if engine == 'edge':
        return edge_tts is not None
    if engine == 'elevenlabs':
        return bool((_read_json(APIKEYS_FILE, {}) or {}).get('elevenlabs'))
    return False


def _tts_engines(hebrew):
    """Engines to try, in order, for one request."""
    primary = TTS_HE_ENGINE if hebrew else TTS_EN_ENGINE
    if primary == 'auto':
        primary = 'azure' if _engine_available('azure') else 'edge'
    chain = [primary]
    if TTS_FALLBACK != 'none':
        chain += [e for e in ('azure', 'edge') if e not in chain and _engine_available(e)]
    return chain


def _tts_any_available():
    return any(_engine_available(e) for e in _tts_engines(True) + _tts_engines(False))


async def azure_speak(http, text, hebrew):
    """Speak with Azure Speech (REST). No word timings come back: the page spreads the words
    over the audio's duration itself."""
    key, region = _azure_keys()
    spoken = hebrew_text.prepare(text) if hebrew else text.strip()
    voice = EDGE_VOICE_HE if hebrew else EDGE_VOICE_EN
    lang = voice[:5]
    attr = lambda v: xml_escape(v, {"'": '&apos;'})
    ssml = (f"<speak version='1.0' xml:lang='{attr(lang)}'><voice name='{attr(voice)}'>"
            f"<prosody rate='{attr(EDGE_RATE)}'>{xml_escape(spoken)}</prosody></voice></speak>")
    t0 = time.monotonic()
    async with http.post(f"{AZURE_TTS_URL.format(region=region)}/cognitiveservices/v1",
                         data=ssml.encode('utf-8'),
                         headers={'Ocp-Apim-Subscription-Key': key,
                                  'Content-Type': 'application/ssml+xml',
                                  'X-Microsoft-OutputFormat': 'audio-24khz-48kbitrate-mono-mp3',
                                  'User-Agent': 'jarvis'},
                         timeout=aiohttp.ClientTimeout(total=30)) as r:
        audio = await r.read()
        if r.status != 200 or not audio:
            raise RuntimeError(f'Azure TTS HTTP {r.status}: {audio[:200]!r}')
    log.info('TTS ok: azure voice=%s chars=%d in %.1fs', voice, len(text), time.monotonic() - t0)
    await _count_azure(len(spoken))
    return {'audio_base64': base64.b64encode(audio).decode(), 'alignment': None}


async def speech_audio(http, text):
    """MP3 bytes of `text` from Azure or Edge (for Telegram voice replies), or None."""
    hebrew = bool(_HEBREW_RE.search(text))
    for engine in _tts_engines(hebrew):
        if engine not in ('azure', 'edge') or not _engine_available(engine):
            continue
        try:
            res = await (azure_speak(http, text, hebrew) if engine == 'azure' else edge_speak(text, hebrew))
            return base64.b64decode(res['audio_base64'])
        except Exception as e:
            log.error('%s TTS failed: %s', engine, e)
    return None


async def azure_transcribe(http, audio, content_type, seconds):
    """Speech to text with Azure Speech (REST, short audio up to 60 s).
    Returns (text, None) or (None, reason)."""
    key, region = _azure_keys()
    if not key:
        return None, 'no-key'
    d = azure_usage()
    if AZURE_STT_MONTHLY_SEC > 0 and d['stt_seconds'] >= AZURE_STT_MONTHLY_SEC:
        return None, 'quota'
    for lang in STT_LANGS:
        url = (f"{AZURE_STT_URL.format(region=region)}/speech/recognition/conversation/"
               f"cognitiveservices/v1?language={lang}&format=simple")
        t0 = time.monotonic()
        async with http.post(url, data=audio, headers={
                'Ocp-Apim-Subscription-Key': key, 'Content-Type': content_type,
                'Accept': 'application/json', 'User-Agent': 'jarvis'},
                timeout=aiohttp.ClientTimeout(total=40)) as r:
            body = await r.read()
        d = azure_usage(); d['stt_seconds'] += max(1, int(seconds)); _write_json_private(USAGE_FILE, d)
        if r.status != 200:
            log.error('Azure STT HTTP %s: %s', r.status, body[:200])
            return None, 'error'
        try:
            res = json.loads(body)
        except ValueError:
            return None, 'error'
        text = (res.get('DisplayText') or '').strip()
        log.info('STT %s: %s in %.1fs', lang, res.get('RecognitionStatus'), time.monotonic() - t0)
        if res.get('RecognitionStatus') == 'Success' and text:
            return text, None
    return None, 'no-speech'


async def _edge_once(spoken, voice):
    comm = edge_tts.Communicate(spoken, voice, rate=EDGE_RATE, boundary='WordBoundary')
    audio, chars, starts = bytearray(), [], []
    async for chunk in comm.stream():
        if chunk['type'] == 'audio':
            audio.extend(chunk.get('data') or b'')
        elif chunk['type'] == 'WordBoundary':
            t = chunk['offset'] / 10_000_000  # 100 ns ticks
            if chars:
                chars.append(' '); starts.append(t)
            for ch in chunk['text']:
                chars.append(ch); starts.append(t)
    if not audio:
        raise RuntimeError('Edge TTS returned no audio')
    return {'audio_base64': base64.b64encode(bytes(audio)).decode(),
            'alignment': {'characters': chars, 'character_start_times_seconds': starts}}


async def edge_speak(text, hebrew):
    """Speak with Edge TTS; returns the same JSON shape as ElevenLabs /with-timestamps.
    Hedged: a second identical request starts if the first is slow; the first to finish wins."""
    spoken = hebrew_text.prepare(text) if hebrew else text.strip()
    voice = EDGE_VOICE_HE if hebrew else EDGE_VOICE_EN
    t0 = time.monotonic()
    tasks = {asyncio.create_task(_edge_once(spoken, voice))}
    hedged, error = False, None
    try:
        while tasks:
            left = 60 - (time.monotonic() - t0)
            if left <= 0:
                raise asyncio.TimeoutError('Edge TTS timed out')
            wait = min(left, EDGE_HEDGE_SEC) if EDGE_HEDGE_SEC > 0 and not hedged else left
            done, tasks = await asyncio.wait(tasks, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task.exception() is None:
                    log.info('TTS ok: edge voice=%s chars=%d in %.1fs%s', voice, len(text),
                             time.monotonic() - t0, ' (hedged)' if hedged else '')
                    return task.result()
                error = task.exception()
            if not hedged and EDGE_HEDGE_SEC > 0 and (not done or error):
                hedged = True  # slow or failed: race an identical request
                tasks.add(asyncio.create_task(_edge_once(spoken, voice)))
        raise error or RuntimeError('Edge TTS failed')
    finally:
        for task in tasks:
            task.cancel()


async def handle_tts(request):
    """Text to speech for the page. Returns ElevenLabs' /with-timestamps JSON shape from
    Azure, Edge TTS or ElevenLabs, depending on the language and JARVIS_TTS_* settings;
    if an engine fails the next one in _tts_engines() is tried."""
    if not authorized(request):
        return unauthorized()
    try:
        data = await request.json()
    except Exception:
        return web.json_response({'error': 'Invalid JSON'}, status=400)
    text = str(data.get('text', ''))
    if not text.strip() or len(text) > TTS_MAX_CHARS:
        return web.json_response({'error': 'Bad text length'}, status=400)
    hebrew = bool(_HEBREW_RE.search(text))
    resp = web.json_response({'error': 'No TTS engine available'}, status=503)
    for engine in _tts_engines(hebrew):
        if engine == 'elevenlabs':
            resp = await _elevenlabs_tts(request, data, text, hebrew)
            if resp.status == 200:
                return resp
            log.info('ElevenLabs failed (%s); trying the next engine', resp.status)
            continue
        if not _engine_available(engine):
            continue
        try:
            if engine == 'azure':
                return web.json_response(await azure_speak(request.app['http'], text, hebrew))
            if engine == 'edge':
                return web.json_response(await edge_speak(text, hebrew))
        except Exception as e:
            log.error('%s TTS failed: %s', engine, e)
            resp = web.json_response({'error': 'TTS failed'}, status=502)
    return resp


async def _elevenlabs_tts(request, data, text, hebrew):
    key = (_read_json(APIKEYS_FILE, {}) or {}).get('elevenlabs', '')
    if not key:
        return web.json_response({'error': 'ElevenLabs key not configured'}, status=503)
    voice_id = str(data.get('voice_id', ''))
    model_id = str(data.get('model_id', 'eleven_turbo_v2'))
    settings = data.get('voice_settings')
    if not _VOICE_ID_RE.match(voice_id) or not _MODEL_ID_RE.match(model_id):
        return web.json_response({'error': 'Bad voice_id or model_id'}, status=400)
    if hebrew:
        model_id = TTS_MODEL_HE
    elif TTS_MODEL_EN:
        model_id = TTS_MODEL_EN
    body = {'text': text, 'model_id': model_id}
    if model_id in ('eleven_v3', 'eleven_v4'):
        # v3/v4 take a few fixed stability steps and no style/speed; keep it to a safe default.
        body['voice_settings'] = {'stability': 0.5}
    elif isinstance(settings, dict):
        body['voice_settings'] = {k: v for k, v in settings.items()
                                  if k in ('stability', 'similarity_boost', 'style', 'use_speaker_boost', 'speed')}
    try:
        async with request.app['http'].post(
                f'{ELEVENLABS_URL}/v1/text-to-speech/{voice_id}/with-timestamps',
                json=body, headers={'xi-api-key': key},
                timeout=aiohttp.ClientTimeout(total=60)) as r:
            payload = await r.read()
            if r.status != 200:
                log.warning('ElevenLabs error %s (model %s): %s', r.status, model_id, payload[:300])
            else:
                log.info('TTS ok: model=%s chars=%d', model_id, len(text))
            return web.Response(body=payload, status=r.status,
                                content_type=r.content_type or 'application/json')
    except Exception as e:
        log.error('ElevenLabs request failed: %s', e)
        return web.json_response({'error': 'TTS service unreachable'}, status=502)


async def handle_upload(request):
    if not authorized(request):
        return unauthorized()
    try:
        data = await request.json()
    except Exception:
        return web.json_response({'error': 'Invalid JSON'}, status=400)
    raw = data.get('data', '')
    if not raw.startswith('data:image/'):
        return web.json_response({'error': 'Not an image data URL'}, status=400)
    try:
        header, b64 = raw.split(',', 1)
        img = base64.b64decode(b64 + '==')
    except Exception:
        return web.json_response({'error': 'Bad base64'}, status=400)
    if len(img) > UPLOAD_MAX_BYTES:
        return web.json_response({'error': 'Image too large'}, status=413)
    fname = f"{uuid.uuid4().hex}.{'jpg' if 'jpeg' in header else 'png'}"
    with open(os.path.join(UPLOAD_DIR, fname), 'wb') as f:
        f.write(img)
    prune_uploads()
    log.info('Image uploaded: %s (%d bytes)', fname, len(img))
    # Images stay private on the server; the page only needs a reference to put in the message.
    return web.json_response({'url': f'upload://{fname}'})


async def _tuya_call(fn, *args):
    if tuya is None:
        raise RuntimeError('Tuya module not available')
    return await asyncio.get_running_loop().run_in_executor(None, fn, *args)


async def handle_tuya_devices(request):
    if not authorized(request):
        return unauthorized()
    try:
        return web.json_response({'devices': await _tuya_call(tuya.list_devices)})
    except Exception as e:
        log.error('Tuya devices error: %s', e)
        return web.json_response({'error': str(e)}, status=502)


async def handle_tuya_status(request):
    if not authorized(request):
        return unauthorized()
    try:
        return web.json_response({'status': await _tuya_call(tuya.device_status, request.match_info['device_id'])})
    except Exception as e:
        log.error('Tuya status error: %s', e)
        return web.json_response({'error': str(e)}, status=502)


async def handle_tuya_control(request):
    if not authorized(request):
        return unauthorized()
    try:
        data = await request.json()
    except Exception:
        return web.json_response({'error': 'Invalid JSON'}, status=400)
    device_id, commands = data.get('device_id', ''), data.get('commands', [])
    if not device_id or not commands:
        return web.json_response({'error': 'Missing device_id or commands'}, status=400)
    try:
        return web.json_response({'result': await _tuya_call(tuya.send_commands, device_id, commands)})
    except Exception as e:
        log.error('Tuya control error: %s', e)
        return web.json_response({'error': str(e)}, status=502)


async def handle_db_queries(request):
    if not authorized(request):
        return unauthorized()
    try:
        limit = min(int(request.query.get('limit', 100)), 1000)
        offset = max(int(request.query.get('offset', 0)), 0)
    except ValueError:
        return web.json_response({'error': 'Bad limit/offset'}, status=400)

    def _read():
        con = sqlite3.connect(DB_FILE)
        con.row_factory = sqlite3.Row
        rows = con.execute('SELECT * FROM queries ORDER BY id DESC LIMIT ? OFFSET ?', (limit, offset)).fetchall()
        total = con.execute('SELECT COUNT(*) FROM queries').fetchone()[0]
        con.close()
        return total, [dict(r) for r in rows]

    try:
        total, rows = await asyncio.get_running_loop().run_in_executor(None, _read)
        return web.json_response({'total': total, 'rows': rows})
    except Exception as e:
        return web.json_response({'error': str(e)}, status=500)


# ── WebSocket ─────────────────────────────────────────────────────────────────

RESET_COMMANDS = {'/new', '/reset', 'new conversation'}


# ── Owner notifications (reminders, warnings) ──────────────────────────────────
# Chat replies go only to the WebSocket that asked. Things nobody asked for at that moment
# (reminders, scheduled tasks, quota warnings) go to every connected page, and are kept in
# the outbox when no page is open, to be shown on the next connect.

clients = set()          # connected, authenticated WebSockets
OUTBOX_MAX_AGE = 24 * 3600


def _outbox_add(item):
    box = [x for x in _read_json(OUTBOX_FILE, []) if time.time() - x.get('ts', 0) < OUTBOX_MAX_AGE]
    box.append(item)
    _write_json_private(OUTBOX_FILE, box[-50:])


async def notify_owner(text, kind='notice', speak=False, devices_changed=False):
    """kind: 'notice' (system line) or 'reminder'/'task' (spoken Jarvis message)."""
    item = {'ts': time.time(), 'kind': kind, 'text': text, 'speak': speak,
            'devicesChanged': devices_changed}
    delivered = 0
    for ws in list(clients):
        if await _send_notice(ws, item):
            delivered += 1
    if not delivered:
        _outbox_add(item)
    chat_log(f'{kind.upper()}: {text}' + ('' if delivered else ' (no page open - kept for later)'))
    await telegram_send(text, kind)
    return delivered


async def _send_notice(ws, item, late=False):
    payload = {'kind': item['kind'], 'text': item['text'], 'speak': item.get('speak', False),
               'ts': int(item['ts'] * 1000), 'late': late}
    if item.get('devicesChanged'):
        payload['devicesChanged'] = True
    try:
        await _send(ws, {'type': 'event', 'event': 'jarvis.notify', 'payload': payload})
        return not ws.closed
    except Exception:
        return False


async def flush_outbox(ws):
    box = _read_json(OUTBOX_FILE, [])
    if not box:
        return
    _write_json_private(OUTBOX_FILE, [])
    for item in box:
        if time.time() - item.get('ts', 0) < OUTBOX_MAX_AGE:
            await _send_notice(ws, item, late=True)


def _telegram_keys():
    keys = _read_json(APIKEYS_FILE, {}) or {}
    token, chat = str(keys.get('telegram_bot_token') or ''), str(keys.get('telegram_chat_id') or '')
    if re.fullmatch(r'\d{5,15}:[A-Za-z0-9_-]{30,64}', token) and re.fullmatch(r'-?\d{1,20}', chat):
        return token, chat
    return None, None


http_client = None   # aiohttp session, set when the app starts


async def telegram_send(text, kind):
    """Also sends reminders, scheduled-task results and warnings to the owner's Telegram
    (bot token + chat id saved with ./scripts/jarvis.sh telegram)."""
    token, chat = _telegram_keys()
    if not token or http_client is None:
        return False
    icon = {'reminder': '\u23f0', 'task': '\U0001f916', 'notice': '\u2139\ufe0f'}.get(kind, '')
    try:
        async with http_client.post(f'{TELEGRAM_URL}/bot{token}/sendMessage',
                                    json={'chat_id': chat, 'text': f'{icon} {text}'.strip()[:4000]},
                                    timeout=aiohttp.ClientTimeout(total=15)) as r:
            if r.status != 200:
                log.error('Telegram send failed: HTTP %s', r.status)  # never log the token
                return False
        return True
    except Exception as e:
        log.error('Telegram send failed: %s', e.__class__.__name__)
        return False


# ── Telegram conversation ──────────────────────────────────────────────────────
# Long polling (no inbound port or webhook needed). Only the owner's chat is answered; it
# shares the one Claude conversation with the page. Replies go back to Telegram only.

TG_TEXT_MAX = 4000


async def _tg(method, token, timeout=20, **kw):
    async with http_client.post(f'{TELEGRAM_URL}/bot{token}/{method}', timeout=aiohttp.ClientTimeout(total=timeout),
                                **kw) as r:
        try:
            data = await r.json(content_type=None)
        except Exception:
            data = {}
        return r.status, data


async def _tg_send_text(token, chat, text):
    for i in range(0, len(text), TG_TEXT_MAX):
        status, _ = await _tg('sendMessage', token, json={'chat_id': chat, 'text': text[i:i + TG_TEXT_MAX]})
        if status != 200:
            log.error('Telegram sendMessage: HTTP %s', status)


async def _tg_download(token, file_id, max_bytes):
    status, data = await _tg('getFile', token, json={'file_id': file_id})
    path = (data.get('result') or {}).get('file_path')
    if status != 200 or not path or (data['result'].get('file_size') or 0) > max_bytes:
        return None
    async with http_client.get(f'{TELEGRAM_URL}/file/bot{token}/{path}',
                               timeout=aiohttp.ClientTimeout(total=60)) as r:
        if r.status != 200:
            return None
        body = await r.content.read(max_bytes + 1)
        return body if len(body) <= max_bytes else None


async def _tg_keep_status(token, chat, action):
    """'typing…' / 'recording voice…' in the chat until cancelled."""
    while True:
        try:
            await _tg('sendChatAction', token, timeout=10, json={'chat_id': chat, 'action': action})
        except Exception:
            pass
        await asyncio.sleep(4.5)


TG_SAY = {
    'quota': 'Voice messages are paused: this month\'s free speech recognition is used up. Please type instead.',
    'no-key': 'I can\'t understand voice messages yet (Azure Speech is not set up). Please type instead.',
    'no-speech': 'I couldn\'t make out any words in that voice message. Could you try again?',
    'error': 'Speech recognition failed just now. Please try again or type.',
    'long': 'Please keep voice messages under a minute.',
}


async def telegram_handle(token, chat, msg):
    text = (msg.get('text') or msg.get('caption') or '').strip()
    images, voice_in = [], False
    if text.lower() in ('/start', '/help'):
        await _tg_send_text(token, chat, 'JARVIS here. Write or send me a voice message. /new starts a fresh conversation.')
        return
    if text.lower() in RESET_COMMANDS:
        await agent.new_conversation()
        chat_log('\u2014 new conversation (Telegram) \u2014')
        await _tg_send_text(token, chat, 'New conversation started.')
        return
    voice = msg.get('voice')
    if voice:
        if (voice.get('duration') or 0) > 60:
            await _tg_send_text(token, chat, TG_SAY['long'])
            return
        status = asyncio.create_task(_tg_keep_status(token, chat, 'typing'))
        try:
            audio = await _tg_download(token, voice['file_id'], 2 * 1024 * 1024)
            heard, why = (await azure_transcribe(http_client, audio, 'audio/ogg; codecs=opus',
                                                 voice.get('duration') or 1)) if audio else (None, 'error')
        finally:
            status.cancel()
        if not heard:
            await _tg_send_text(token, chat, TG_SAY[why])
            return
        text, voice_in = heard, True
    if msg.get('photo'):
        fitting = [p for p in msg['photo'] if (p.get('file_size') or 0) <= UPLOAD_MAX_BYTES]
        data = await _tg_download(token, fitting[-1]['file_id'], UPLOAD_MAX_BYTES) if fitting else None
        if data:
            images.append(('image/jpeg', base64.b64encode(data).decode()))
            name = f'{uuid.uuid4().hex}.jpg'
            with open(os.path.join(UPLOAD_DIR, name), 'wb') as f:
                f.write(data)
            text = (text or 'What do you see?') + '\n\n(A photo from my phone is attached.)'
    if not text:
        await _tg_send_text(token, chat, 'I can read text, voice messages and photos.')
        return

    chat_log(f'TELEGRAM{" (voice)" if voice_in else ""}: {text}')
    prefix = '(Telegram voice message, transcribed) ' if voice_in else '(Telegram) '
    speak_back = TELEGRAM_VOICE_REPLY == 'always' or (TELEGRAM_VOICE_REPLY == 'voice' and voice_in)
    status = asyncio.create_task(_tg_keep_status(token, chat, 'record_voice' if speak_back else 'typing'))
    try:
        res = await agent.ask(prefix + text, images)
    finally:
        status.cancel()
    if res['error']:
        await _tg_send_text(token, chat, friendly_error(res['error']))
        return
    reply = re.sub(r'\[TUYA:[^\]]+\]', '', res['text'] or '').strip() or '(no reply)'
    chat_log(f'JARVIS (Telegram): {reply}')
    usage = res['usage'] or {}
    in_tok = (usage.get('input_tokens') or 0) + (usage.get('cache_read_input_tokens') or 0) \
        + (usage.get('cache_creation_input_tokens') or 0)
    await db_log_query(f'[telegram] {text}', reply, in_tok or None, usage.get('output_tokens'), res['cost'])
    audio = await speech_audio(http_client, reply[:TTS_MAX_CHARS]) if speak_back else None
    if audio:
        form = aiohttp.FormData()
        form.add_field('chat_id', chat)
        form.add_field('caption', reply[:1000])
        form.add_field('voice', audio, filename='jarvis.mp3', content_type='audio/mpeg')
        status_code, _ = await _tg('sendVoice', token, timeout=60, data=form)
        if status_code == 200 and len(reply) <= 1000:
            return
    await _tg_send_text(token, chat, reply)


async def telegram_loop():
    state = _read_json(TELEGRAM_STATE_FILE, {})
    offset = state.get('offset')
    last_warn = ''
    while True:
        token, chat = _telegram_keys()
        if not TELEGRAM_CHAT or not token or http_client is None:
            await asyncio.sleep(10)
            continue
        try:
            params = {'timeout': 25, 'allowed_updates': ['message']}
            if offset:
                params['offset'] = offset
            status, data = await _tg('getUpdates', token, timeout=40, json=params)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning('Telegram polling: %s', e.__class__.__name__)
            await asyncio.sleep(5)
            continue
        if status != 200:
            warn = f'HTTP {status}'
            if warn != last_warn:  # never log the token
                log.warning('Telegram polling: %s%s', warn,
                            ' (another getUpdates is running, e.g. ./scripts/jarvis.sh telegram)' if status == 409 else '')
                last_warn = warn
            await asyncio.sleep(30 if status in (401, 404, 409) else 5)
            continue
        last_warn = ''
        for upd in data.get('result') or []:
            offset = upd['update_id'] + 1
            _write_json_private(TELEGRAM_STATE_FILE, {'offset': offset})
            msg = upd.get('message') or {}
            if not msg:
                continue
            sender = str((msg.get('chat') or {}).get('id', ''))
            if sender != chat:
                log.warning('Telegram: ignored a message from another chat (%s)', sender)
                continue
            if 'offset' not in state and time.time() - msg.get('date', 0) > 600:
                continue  # first start: don't answer old messages
            try:
                await telegram_handle(token, chat, msg)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception('Telegram message failed')
                await _tg_send_text(token, chat, 'Something went wrong on the server. Please try again.')
        state['offset'] = offset


# ── Scheduled reminders and tasks ──────────────────────────────────────────────
# Claude adds them with tools/schedule.py (allowlisted); the bridge checks every few seconds
# and delivers what is due: a reminder is said as written, a task is run as a message to
# Claude and its reply is said.

# ── Conversation journal ─────────────────────────────────────────────────────
# After midnight the bridge writes the day's exchanges (page, Telegram, scheduled tasks) to
# memory/journal/YYYY-MM-DD.md: Jarvis can read it back, and the Second Brain imports it.

JOURNAL_SOURCES = (('[telegram] ', 'טלגרם'), ('[scheduled] ', 'משימה מתוזמנת'))


def _journal_text(day):
    """Markdown of one local day's exchanges, or None if there were none."""
    from datetime import datetime, time as dtime, timedelta, timezone
    tz = getattr(schedule, 'TZ', None)
    start = datetime.combine(day, dtime(0, 0), tzinfo=tz) if tz else datetime.combine(day, dtime(0, 0)).astimezone()
    end = start + timedelta(days=1)
    fmt = '%Y-%m-%d %H:%M:%S'
    con = sqlite3.connect(DB_FILE)
    try:
        rows = con.execute(
            'SELECT ts, user_input, jarvis_output FROM queries WHERE ts >= ? AND ts < ? ORDER BY id',
            (start.astimezone(timezone.utc).strftime(fmt), end.astimezone(timezone.utc).strftime(fmt))).fetchall()
    finally:
        con.close()
    rows = [r for r in rows if (r[1] or '').strip() and (r[2] or '').strip()]
    if not rows:
        return None
    out = ['---', 'type: jarvis-log', f'date: {day.isoformat()}', f'exchanges: {len(rows)}', '---', '',
           f"# שיחות עם ג'רוויס — {day.strftime('%d.%m.%Y')}", '']
    for ts, said, reply in rows:
        when = datetime.strptime(ts, fmt).replace(tzinfo=timezone.utc).astimezone(tz).strftime('%H:%M')
        source = 'אפליקציה'
        for prefix, name in JOURNAL_SOURCES:
            if said.startswith(prefix):
                said, source = said[len(prefix):], name
        said = re.sub(r'\[Camera image: upload://[^\]]*\]', '(צילום מהמצלמה)', said).strip()
        reply = reply.strip()
        if len(reply) > 4000:
            reply = reply[:4000] + ' …'
        out += [f'### {when} · {source}', '', f'**אני:** {said}', '', f"**ג'רוויס:** {reply}", '']
    return '\n'.join(out)


def write_missing_journals(today=None):
    """Write the journal of each recent finished day that has none yet. Returns the files written."""
    from datetime import timedelta
    if schedule is None:
        return []
    today = today or schedule.now_local().date()
    written = []
    os.makedirs(JOURNAL_DIR, exist_ok=True)
    for back in range(JOURNAL_DAYS, 0, -1):
        day = today - timedelta(days=back)
        path = os.path.join(JOURNAL_DIR, f'{day.isoformat()}.md')
        if os.path.exists(path):
            continue
        text = _journal_text(day)
        if text is None:
            continue
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(tmp, path)
        written.append(path)
    return written


async def journal_loop():
    while True:
        try:
            for path in await asyncio.to_thread(write_missing_journals):
                log.info('Journal written: %s', os.path.basename(path))
        except Exception as e:
            log.error('Journal failed: %s', e)
        await asyncio.sleep(300)


async def scheduler_loop():
    if schedule is None:
        return
    while True:
        await asyncio.sleep(SCHEDULE_TICK_SEC)
        try:
            due = await asyncio.to_thread(schedule.take_due)
        except Exception as e:
            log.error('Scheduler: %s', e)
            continue
        for item in due:
            asyncio.create_task(run_scheduled(item))


async def run_scheduled(item):
    text = item.get('text', '')
    log.info('Scheduled %s %s: %s', item.get('kind'), item.get('id'), text[:80])
    if item.get('kind') == 'task':
        when = schedule.now_local().strftime('%A %Y-%m-%d %H:%M')
        res = await agent.ask(f'[Scheduled task, {when}. The owner set this up earlier; '
                              f'do it now and reply with what they should hear.] {text}')
        if res['error']:
            await notify_owner(f'Scheduled task failed: {friendly_error(res["error"])}', kind='notice')
            return
        reply = res['text'] or '(no reply)'
        chat_log(f'TASK: {text}')
        await db_log_query(f'[scheduled] {text}', reply, None, (res['usage'] or {}).get('output_tokens'), res['cost'])
        await notify_owner(reply, kind='task', speak=True, devices_changed=res.get('devices_changed'))
    else:
        await notify_owner(text, kind='reminder', speak=True)


async def _send(ws, obj):
    if not ws.closed:
        try:
            await ws.send_str(json.dumps(obj))
        except ConnectionResetError:
            pass


def _chat_final(text, devices_changed=False):
    payload = {'state': 'final', 'sessionKey': 'default',
               'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': text}]}}
    if devices_changed:
        payload['jarvis'] = {'devicesChanged': True}  # page shows "Device updated" + refreshes panel
    return {'type': 'event', 'event': 'chat', 'payload': payload}


async def answer_chat(ws, req_id, message):
    message = (message or '').strip()
    if message.lower() in RESET_COMMANDS:
        await agent.new_conversation()
        chat_log('— new conversation —')
        await _send(ws, _chat_final('New conversation started.'))
        return

    text, images = extract_images(message)
    chat_log(f'YOU: {text}')

    async def progress(desc, label):
        await _send(ws, {'type': 'event', 'event': 'jarvis.status', 'payload': {'message': desc, 'label': label}})

    async def delta(chunk, block):
        if chunk:
            await _send(ws, {'type': 'event', 'event': 'jarvis.delta', 'payload': {'text': chunk, 'block': block}})

    res = await agent.ask(text, images, on_progress=progress, on_delta=delta)
    if res['error']:
        msg = friendly_error(res['error'])
        chat_log(f'ERROR: {msg}')
        await _send(ws, {'type': 'event', 'event': 'jarvis.error', 'payload': {'message': msg}})
        return

    reply = res['text'] or '(no reply)'
    chat_log(f'JARVIS: {reply}')
    usage = res['usage']
    in_tok = (usage.get('input_tokens') or 0) + (usage.get('cache_read_input_tokens') or 0) \
        + (usage.get('cache_creation_input_tokens') or 0)
    await db_log_query(message, reply, in_tok or None, usage.get('output_tokens'), res['cost'])
    await _send(ws, _chat_final(reply, res.get('devices_changed')))


async def answer_chat_safe(ws, req_id, message):
    try:
        await answer_chat(ws, req_id, message)
    except Exception:
        log.exception('Reply failed')
        await _send(ws, {'type': 'event', 'event': 'jarvis.error',
                         'payload': {'message': 'Something went wrong on the server. Please try again.'}})


async def handle_ws(request):
    if not authorized(request):
        log.warning('WS rejected — bad session token')
        return web.Response(status=401, text='Unauthorized')

    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=8 * 1024 * 1024)
    await ws.prepare(request)
    log.info('WS opened from %s', client_ip(request))
    connected = False
    tasks = set()

    await _send(ws, {'type': 'event', 'event': 'connect.challenge', 'payload': {'nonce': secrets.token_urlsafe(16)}})

    async for msg in ws:
        if msg.type != web.WSMsgType.TEXT:
            continue
        try:
            obj = json.loads(msg.data)
        except json.JSONDecodeError:
            continue
        method, req_id = obj.get('method'), obj.get('id')

        if method == 'connect':
            connected = True
            await _send(ws, {'type': 'res', 'id': req_id, 'ok': True,
                             'payload': {'type': 'hello-ok', 'protocol': 3, 'server': 'jarvis-claude',
                                         'version': PAGE_VERSION}})
            clients.add(ws)
            await flush_outbox(ws)
        elif method == 'ping':  # the page checks a socket that may have died while it slept
            await _send(ws, {'type': 'res', 'id': req_id, 'ok': True, 'payload': {'pong': True}})
        elif method == 'chat.send':
            if not connected:
                await _send(ws, {'type': 'res', 'id': req_id, 'ok': False, 'error': 'Not connected'})
                continue
            await _send(ws, {'type': 'res', 'id': req_id, 'ok': True, 'payload': {'status': 'accepted'}})
            t = asyncio.create_task(answer_chat_safe(ws, req_id, obj.get('params', {}).get('message', '')))
            tasks.add(t)
            t.add_done_callback(tasks.discard)
        elif obj.get('type') == 'req':
            await _send(ws, {'type': 'res', 'id': req_id, 'ok': False, 'error': f'Unsupported method: {method}'})

    clients.discard(ws)
    log.info('WS closed (%d replies still running — they will be logged)', len(tasks))
    return ws


# ── App ───────────────────────────────────────────────────────────────────────

def make_app():
    _db_init()
    prune_uploads()
    app = web.Application(client_max_size=4 * 1024 * 1024)

    async def http_session(app):
        global http_client
        app['http'] = http_client = aiohttp.ClientSession()
        yield
        await app['http'].close()
    app.cleanup_ctx.append(http_session)

    async def close_sockets(app):
        # On restart (every deploy), close the pages' sockets at once instead of letting them
        # hang until the process is killed, so they reconnect to the new bridge right away.
        for ws in list(clients):
            await ws.close(code=aiohttp.WSCloseCode.SERVICE_RESTART, message=b'restarting')
    app.on_shutdown.append(close_sockets)

    async def scheduler(app):
        task = asyncio.create_task(scheduler_loop())
        yield
        task.cancel()
    app.cleanup_ctx.append(scheduler)

    async def journal(app):
        task = asyncio.create_task(journal_loop())
        yield
        task.cancel()
    app.cleanup_ctx.append(journal)

    async def telegram(app):
        task = asyncio.create_task(telegram_loop())
        yield
        task.cancel()
    app.cleanup_ctx.append(telegram)

    async def claude_process(app):
        warm = asyncio.create_task(agent.warm())  # ready before the first message
        yield
        warm.cancel()
        await agent._stop()
    app.cleanup_ctx.append(claude_process)
    app.router.add_get('/health', handle_health)
    app.router.add_get('/page', handle_page)
    app.router.add_post('/login', handle_login)
    app.router.add_get('/session', handle_session)
    app.router.add_get('/manifest.webmanifest', handle_manifest)
    app.router.add_get('/icons/{name}', handle_icon)
    app.router.add_get('/fonts/{name}', handle_font)
    app.router.add_post('/logout', handle_logout)
    app.router.add_get('/config', handle_config)
    app.router.add_post('/tts', handle_tts)
    app.router.add_post('/upload-image', handle_upload)
    app.router.add_get('/ws', handle_ws)
    app.router.add_get('/tuya/devices', handle_tuya_devices)
    app.router.add_get('/tuya/status/{device_id}', handle_tuya_status)
    app.router.add_post('/tuya/control', handle_tuya_control)
    app.router.add_get('/db/queries', handle_db_queries)
    return app


if __name__ == '__main__':
    log.info('JARVIS bridge on %s:%d — agent dir %s, data dir %s', HOST, PORT, AGENT_DIR, DATA_DIR)
    if agent.session_id:
        log.info('Resuming Claude conversation %s', agent.session_id)
    web.run_app(make_app(), host=HOST, port=PORT, access_log=None)
