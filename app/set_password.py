#!/usr/bin/env python3
"""Create or change the Jarvis web login. Usage: python3 set_password.py [username]"""

import getpass, json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault('JARVIS_AGENT_DIR', '/nonexistent')  # don't need tools here
from jarvis_proxy import AUTH_FILE, _write_json_private, hash_password  # noqa: E402


def main():
    current = {}
    try:
        with open(AUTH_FILE) as f:
            current = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    username = sys.argv[1] if len(sys.argv) > 1 else (input(f"Username [{current.get('username', '')}]: ").strip()
                                                         or current.get('username', ''))
    if not username:
        sys.exit('Username required')
    pw = getpass.getpass('New password: ')
    if len(pw) < 12:
        sys.exit('Use at least 12 characters — this login protects an AI agent on your server.')
    if pw != getpass.getpass('Repeat password: '):
        sys.exit('Passwords do not match')
    _write_json_private(AUTH_FILE, {'username': username, 'pass_hash': hash_password(pw)})
    print(f'Saved login for {username!r} to {AUTH_FILE}')


if __name__ == '__main__':
    main()
