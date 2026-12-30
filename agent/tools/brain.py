#!/usr/bin/env python3
"""Read-only access to the owner's Second Brain (an Obsidian wiki) for Jarvis.

The wiki folder is mounted read-only into the container at /agent/brain (docker-compose.yml,
JARVIS_BRAIN_WIKI), so nothing here can change it; this script only lists, searches and reads.

  python3 tools/brain.py index                 the wiki's catalog (start here)
  python3 tools/brain.py search "שינה"          pages containing the words, best first
  python3 tools/brain.py read "שינה"            a page by name, alias or path
  python3 tools/brain.py list [folder]         page names (entities, concepts, journal, ...)
  python3 tools/brain.py recent [N]            the N most recently changed pages

Output is plain text, cut to a readable size.
"""
import os, re, sys, time

BRAIN = os.path.realpath(os.environ.get('JARVIS_BRAIN_DIR', os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), 'brain')))
EXTS = ('.md', '.csv')
MAX_READ = 12000        # characters of one page
MAX_FILES = 5000
MAX_FILE_BYTES = 2_000_000


def fail(msg):
    print(msg)
    sys.exit(1)


def inside(path):
    """The real path, if it is inside the wiki (no way out through .. or links)."""
    real = os.path.realpath(path)
    return real if real == BRAIN or real.startswith(BRAIN + os.sep) else None


def pages():
    out = []
    for root, dirs, files in os.walk(BRAIN):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
        for f in sorted(files):
            if f.endswith(EXTS) and not f.startswith('.'):
                p = inside(os.path.join(root, f))
                if p and os.path.isfile(p):
                    out.append(p)
                    if len(out) >= MAX_FILES:
                        return out
    return out


def rel(p):
    return os.path.relpath(p, BRAIN)


def text_of(p):
    try:
        if os.path.getsize(p) > MAX_FILE_BYTES:
            return ''
        with open(p, encoding='utf-8', errors='replace') as f:
            return f.read()
    except OSError:
        return ''


def aliases(text):
    m = re.search(r'^aliases:\s*\[(.*?)\]', text, re.M)
    return [a.strip().strip('"\'') for a in m.group(1).split(',')] if m else []


def find_page(name):
    name = name.strip().strip('[]').split('|')[0].strip()
    if not name:
        fail('Give a page name.')
    for cand in (os.path.join(BRAIN, name), os.path.join(BRAIN, name + '.md')):
        real = inside(cand)                               # follows links, then checks
        if real and os.path.isfile(real) and real.endswith(EXTS):
            return real
    want = name.lower().removesuffix('.md')
    all_pages = pages()
    for p in all_pages:                                   # file name
        if os.path.splitext(os.path.basename(p))[0].lower() == want:
            return p
    for p in all_pages:                                   # title or alias
        t = text_of(p)
        m = re.search(r'^title:\s*(.+)$', t, re.M)
        names = aliases(t) + ([m.group(1).strip().strip('"\'')] if m else [])
        if any(n.lower() == want for n in names):
            return p
    return None


def cmd_read(args):
    p = find_page(' '.join(args))
    if not p:
        fail(f'No page named "{" ".join(args)}". Try: search "{" ".join(args)}"')
    t = text_of(p)
    print(f'# {rel(p)}\n')
    print(t[:MAX_READ] + (f'\n… (cut; {len(t) - MAX_READ} more characters)' if len(t) > MAX_READ else ''))


def cmd_search(args):
    words = [w.lower() for w in ' '.join(args).split() if w.strip()]
    if not words:
        fail('Give words to search for.')
    hits = []
    for p in pages():
        t = text_of(p)
        low, name = t.lower(), rel(p).lower()
        if not all(w in low or w in name for w in words):
            continue
        score = sum(low.count(w) + 5 * name.count(w) for w in words)
        lines = [ln.strip() for ln in t.splitlines() if any(w in ln.lower() for w in words)]
        hits.append((score, p, lines))
    hits.sort(key=lambda h: -h[0])
    if not hits:
        print('Nothing found. Try fewer or different words (Hebrew and English spellings).')
        return
    print(f'{len(hits)} page(s); best first:')
    for _, p, lines in hits[:12]:
        print(f'\n## {rel(p)}')
        for ln in lines[:4]:
            print('  ' + (ln[:220] + '…' if len(ln) > 220 else ln))


def cmd_list(args):
    sub = inside(os.path.join(BRAIN, args[0])) if args else BRAIN
    if not sub or not os.path.isdir(sub):
        fail('No such folder. Folders: ' + ', '.join(sorted(
            d for d in os.listdir(BRAIN) if os.path.isdir(os.path.join(BRAIN, d)) and not d.startswith('.'))))
    ps = [p for p in pages() if p.startswith(sub + os.sep)]
    print(f'{len(ps)} page(s):')
    for p in ps[:300]:
        print(rel(p))


def cmd_recent(args):
    n = int(args[0]) if args and args[0].isdigit() else 10
    ps = sorted(pages(), key=lambda p: -os.path.getmtime(p))[:max(1, min(n, 50))]
    for p in ps:
        print(time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime(p))), rel(p))


def main():
    if not os.path.isdir(BRAIN) or not os.listdir(BRAIN):
        fail('The Second Brain is not connected (the owner can connect it on the server with: '
             './scripts/jarvis.sh brain).')
    cmd, args = (sys.argv[1] if len(sys.argv) > 1 else 'index'), sys.argv[2:]
    if cmd == 'index':
        cmd_read(['index.md'])
    elif cmd in ('read', 'search', 'list', 'recent'):
        globals()['cmd_' + cmd](args)
    else:
        fail(__doc__)


if __name__ == '__main__':
    try:
        main()
    except BrokenPipeError:
        sys.exit(0)
