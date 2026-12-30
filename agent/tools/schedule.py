#!/usr/bin/env python3
"""Reminders and scheduled tasks for Jarvis.

Claude runs this script (it is the only scheduling command in agent/permissions.json); the bridge
imports it and calls take_due() every few seconds to deliver what is due.

  python3 tools/schedule.py now
  python3 tools/schedule.py add --text "Take out the laundry" --at "18:00"
  python3 tools/schedule.py add --text "Take out the laundry" --at "2026-12-31 18:00"
  python3 tools/schedule.py add --text "Stand up and stretch" --in 45m
  python3 tools/schedule.py add --kind task --text "What's the weather today?" --daily 07:30 --days workdays
  python3 tools/schedule.py list
  python3 tools/schedule.py remove <id>

kind: reminder (default) = the text is said to the owner as written;
      task = the text is sent to Jarvis as a message at that time and the reply is said.
--days: comma list of sun,mon,tue,wed,thu,fri,sat, or workdays (sun-thu), weekend (fri,sat), all.
Times are local (JARVIS_TZ, default Asia/Jerusalem). Output is JSON.
"""
import argparse, fcntl, json, os, re, secrets, sys, time
from contextlib import contextmanager
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get('JARVIS_TZ', 'Asia/Jerusalem'))
except Exception:  # no tz database: fall back to the system's local time
    TZ = None

DATA_DIR = os.environ.get('JARVIS_DATA', '/data')
FILE = os.path.join(DATA_DIR, 'schedules.json')
LOCK = os.path.join(DATA_DIR, 'schedules.lock')
MAX_ITEMS = 100
MAX_TEXT = 1000
RECURRING_GRACE = 15 * 60   # a daily item more than this late (bridge was down) is skipped, not run

DAY_NAMES = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']   # datetime.weekday() order
DAY_GROUPS = {'workdays': ['sun', 'mon', 'tue', 'wed', 'thu'], 'weekend': ['fri', 'sat'],
              'all': DAY_NAMES, 'daily': DAY_NAMES}


def now_local():
    return datetime.now(TZ) if TZ else datetime.now().astimezone()


def _local(ts):
    return datetime.fromtimestamp(ts, TZ) if TZ else datetime.fromtimestamp(ts).astimezone()


def _fmt(ts):
    return _local(ts).strftime('%a %Y-%m-%d %H:%M')


@contextmanager
def _locked():
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(LOCK, 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


def _load():
    try:
        with open(FILE) as f:
            data = json.load(f)
        return data.get('items', []) if isinstance(data, dict) else []
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _save(items):
    tmp = FILE + '.tmp'
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        json.dump({'items': items}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, FILE)


def parse_days(spec):
    if not spec:
        return None
    days = []
    for part in re.split(r'[,\s]+', spec.strip().lower()):
        if not part:
            continue
        if part in DAY_GROUPS:
            days += DAY_GROUPS[part]
        elif part[:3] in DAY_NAMES:
            days.append(part[:3])
        else:
            raise ValueError(f'unknown day {part!r} (use sun,mon,... or workdays/weekend/all)')
    days = sorted(set(days), key=DAY_NAMES.index)
    return None if len(days) == 7 else days


def _hhmm(s):
    m = re.fullmatch(r'(\d{1,2}):(\d{2})', s.strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ValueError(f'bad time {s!r} (use HH:MM, 24-hour)')
    return int(m[1]), int(m[2])


def next_daily(hhmm, days, after):
    """First time at HH:MM on an allowed day strictly after `after` (aware datetime)."""
    h, m = _hhmm(hhmm)
    for i in range(0, 9):
        d = (after + timedelta(days=i)).replace(hour=h, minute=m, second=0, microsecond=0)
        if TZ:  # re-attach so DST changes are handled
            d = datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)
        if d > after and (not days or DAY_NAMES[d.weekday()] in days):
            return d.timestamp()
    raise ValueError('no matching day')


def parse_at(s, now):
    s = s.strip().replace('T', ' ')
    if re.fullmatch(r'\d{1,2}:\d{2}', s):
        h, m = _hhmm(s)
        d = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if d <= now:
            d += timedelta(days=1)
        return d.timestamp()
    try:
        d = datetime.strptime(s, '%Y-%m-%d %H:%M')
    except ValueError:
        raise ValueError(f'bad --at {s!r} (use "HH:MM" or "YYYY-MM-DD HH:MM")')
    d = d.replace(tzinfo=TZ) if TZ else d.astimezone()
    if d.timestamp() <= now.timestamp():
        raise ValueError(f'{s} is in the past (now is {now.strftime("%Y-%m-%d %H:%M")})')
    return d.timestamp()


def parse_in(s):
    m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([mh]?)\s*', s.lower())
    if not m:
        raise ValueError(f'bad --in {s!r} (use e.g. 20m, 2h, or minutes)')
    minutes = float(m[1]) * (60 if m[2] == 'h' else 1)
    if not 0 < minutes <= 60 * 24 * 366:
        raise ValueError('--in must be between 1 minute and a year')
    return time.time() + minutes * 60


def add(text, kind='reminder', at=None, in_=None, daily=None, days=None):
    text = (text or '').strip()
    if not text:
        raise ValueError('--text is required')
    if len(text) > MAX_TEXT:
        raise ValueError(f'--text is longer than {MAX_TEXT} characters')
    if kind not in ('reminder', 'task'):
        raise ValueError('--kind must be reminder or task')
    if sum(x is not None for x in (at, in_, daily)) != 1:
        raise ValueError('give exactly one of --at, --in, --daily')
    now = now_local()
    item = {'id': secrets.token_hex(3), 'kind': kind, 'text': text, 'created': time.time()}
    if daily is not None:
        _hhmm(daily)
        item['daily'], item['days'] = daily.strip(), parse_days(days)
        item['next'] = next_daily(item['daily'], item['days'], now)
    else:
        if days:
            raise ValueError('--days only goes with --daily')
        item['next'] = parse_at(at, now) if at is not None else parse_in(in_)
    with _locked():
        items = _load()
        if len(items) >= MAX_ITEMS:
            raise ValueError(f'too many scheduled items ({MAX_ITEMS}); remove some first')
        items.append(item)
        _save(items)
    return describe(item)


def describe(item):
    d = {'id': item['id'], 'kind': item['kind'], 'text': item['text'], 'next': _fmt(item['next'])}
    if item.get('daily'):
        d['repeats'] = 'daily at ' + item['daily'] + (' on ' + ','.join(item['days']) if item.get('days') else '')
    return d


def list_items():
    with _locked():
        return [describe(i) for i in sorted(_load(), key=lambda i: i['next'])]


def remove(item_id):
    with _locked():
        items = _load()
        keep = [i for i in items if i['id'] != item_id]
        if len(keep) == len(items):
            raise ValueError(f'no item with id {item_id!r}')
        _save(keep)
    return {'removed': item_id}


def take_due(now=None):
    """Called by the bridge: returns the items to deliver now and moves the schedule on."""
    now_ts = time.time() if now is None else now
    due = []
    with _locked():
        items = _load()
        if not items:
            return []
        keep, changed = [], False
        for i in items:
            if i.get('next', 0) > now_ts:
                keep.append(i)
                continue
            changed = True
            late = now_ts - i['next']
            if i.get('daily'):
                if late <= RECURRING_GRACE:
                    due.append(dict(i, late=late))
                after = _local(max(now_ts, i['next'] + 60))
                i['next'] = next_daily(i['daily'], i.get('days'), after)
                keep.append(i)
            else:
                due.append(dict(i, late=late))
        if changed:
            _save(keep)
    return due


def main(argv=None):
    ap = argparse.ArgumentParser(description='Jarvis reminders and scheduled tasks')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('now')
    a = sub.add_parser('add')
    a.add_argument('--text', required=True)
    a.add_argument('--kind', default='reminder', choices=['reminder', 'task'])
    a.add_argument('--at')
    a.add_argument('--in', dest='in_')
    a.add_argument('--daily')
    a.add_argument('--days')
    sub.add_parser('list')
    r = sub.add_parser('remove')
    r.add_argument('id')
    args = ap.parse_args(argv)
    try:
        if args.cmd == 'now':
            n = now_local()
            out = {'now': n.strftime('%A %Y-%m-%d %H:%M'), 'timezone': str(TZ or n.tzinfo)}
        elif args.cmd == 'add':
            out = {'added': add(args.text, args.kind, args.at, args.in_, args.daily, args.days)}
        elif args.cmd == 'list':
            out = {'items': list_items()}
        else:
            out = remove(args.id)
    except ValueError as e:
        print(json.dumps({'error': str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
