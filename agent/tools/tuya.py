#!/usr/bin/env python3
"""
Tuya IoT Cloud client — used two ways:

1. As a CLI tool that Claude (Jarvis) is allowed to run:
     python3 tools/tuya.py devices
     python3 tools/tuya.py status <device_id>
     python3 tools/tuya.py set <device_id> <code> <value>
2. As a library imported by the proxy for the UI's smart-home panel.

Credentials are read from $JARVIS_DATA/apikeys.json (default /data/apikeys.json):
  tuya_client_id, tuya_client_secret, tuya_uid (optional), tuya_region (eu|us)
Claude never sees the credentials: this script reads them itself.
"""

import hashlib, hmac, json, os, sys, time, urllib.request

DATA_DIR     = os.environ.get('JARVIS_DATA', '/data')
APIKEYS_FILE = os.path.join(DATA_DIR, 'apikeys.json')

_creds = None
_token = None
_token_expires = 0.0


class TuyaError(RuntimeError):
    pass


def _get_creds():
    global _creds
    if _creds is None:
        try:
            with open(APIKEYS_FILE) as f:
                keys = json.load(f)
        except FileNotFoundError:
            raise TuyaError(f'{APIKEYS_FILE} not found')
        if not keys.get('tuya_client_id') or not keys.get('tuya_client_secret'):
            raise TuyaError('Tuya credentials not configured in apikeys.json')
        _creds = {
            'client_id':     keys['tuya_client_id'].strip(),
            'client_secret': keys['tuya_client_secret'].strip(),
            'uid':           keys.get('tuya_uid', '').strip(),
            'region':        keys.get('tuya_region', 'eu').strip(),
        }
    return _creds


def _base_url(region):
    return 'https://openapi.tuyaeu.com' if region == 'eu' else 'https://openapi.tuyaus.com'


def _sign(client_id, client_secret, access_token, timestamp, method, path, body=''):
    body_hash = hashlib.sha256(body.encode('utf-8')).hexdigest()
    str_to_sign = '\n'.join([method.upper(), body_hash, '', path])
    message = client_id + access_token + timestamp + str_to_sign
    return hmac.new(client_secret.encode('utf-8'), message.encode('utf-8'),
                    hashlib.sha256).hexdigest().upper()


def _request(method, path, body=None, with_token=True):
    # Note: Tuya IP whitelisting is IPv4-only. Docker's default bridge network is
    # IPv4-only, so requests from the container always leave over IPv4.
    creds = _get_creds()
    token = get_token() if with_token else ''
    ts = str(int(time.time() * 1000))
    body_str = json.dumps(body) if body else ''
    headers = {
        'client_id':    creds['client_id'],
        'access_token': token,
        'sign':         _sign(creds['client_id'], creds['client_secret'], token, ts, method, path, body_str),
        'sign_method':  'HMAC-SHA256',
        't':            ts,
        'Content-Type': 'application/json',
    }
    req = urllib.request.Request(_base_url(creds['region']) + path, method=method,
                                 headers=headers, data=body_str.encode() if body_str else None)
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode() or '{}')
    if not data.get('success'):
        raise TuyaError(f"Tuya error {data.get('code')}: {data.get('msg')}")
    return data.get('result', {})


def get_token():
    global _token, _token_expires
    now = time.time()
    if _token and now < _token_expires - 60:
        return _token
    result = _request('GET', '/v1.0/token?grant_type=1', with_token=False)
    _token = result['access_token']
    _token_expires = now + result.get('expire_time', 7200)
    creds = _get_creds()
    if result.get('uid') and not creds['uid']:
        creds['uid'] = result['uid']
    return _token


def list_devices():
    get_token()  # makes sure uid is known
    uid = _get_creds()['uid']
    result = _request('GET', f'/v1.0/users/{uid}/devices')
    return result if isinstance(result, list) else result.get('list', result.get('devices', []))


def device_status(device_id):
    return _request('GET', f'/v1.0/iot-03/devices/{device_id}/status')


def send_commands(device_id, commands):
    return _request('POST', f'/v1.0/iot-03/devices/{device_id}/commands', body={'commands': commands})


def _parse_value(s):
    low = s.lower()
    if low == 'true':
        return True
    if low == 'false':
        return False
    if s.lstrip('-').isdigit():
        return int(s)
    return s


def _summarize(devices):
    out = []
    for d in devices:
        out.append({
            'id':     d.get('id'),
            'name':   d.get('name'),
            'online': d.get('online'),
            'category': d.get('category'),
            'status': {s.get('code'): s.get('value') for s in d.get('status', []) if isinstance(s, dict)},
        })
    return out


USAGE = """usage:
  tuya.py devices                          list devices with id, name, online, current status
  tuya.py status <device_id>               current status codes of one device
  tuya.py set <device_id> <code> <value>   e.g. set abc123 switch_1 true"""


def main(argv):
    if len(argv) < 2 or argv[1] not in ('devices', 'status', 'set'):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        cmd = argv[1]
        if cmd == 'devices' and len(argv) == 2:
            print(json.dumps(_summarize(list_devices()), ensure_ascii=False, indent=1))
        elif cmd == 'status' and len(argv) == 3:
            print(json.dumps(device_status(argv[2]), ensure_ascii=False, indent=1))
        elif cmd == 'set' and len(argv) == 5:
            result = send_commands(argv[2], [{'code': argv[3], 'value': _parse_value(argv[4])}])
            print(json.dumps({'ok': True, 'result': result}))
        else:
            print(USAGE, file=sys.stderr)
            return 2
    except Exception as e:
        print(json.dumps({'ok': False, 'error': str(e)}))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
