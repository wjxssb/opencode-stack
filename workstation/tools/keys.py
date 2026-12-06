#!/usr/bin/env python3
"""API keys and logins this setup needs on a new machine. Values are never printed.

  python3 tools/keys.py              what is present, what is still a stand-in, what is missing, and how to get each
  python3 tools/keys.py set NAME     type or paste one API key (hidden input); written with mode 0600
  python3 tools/keys.py setup        everything you supply, one after the other: each missing API key (hidden input,
                                     Enter skips it) and each missing login (runs its command after you say yes);
                                     GitHub's login for the snapshot's packs comes first. Then the status again.

The list is manifest/components.json "secrets". Each entry says how a new machine gets it:
  paste      an API key from the provider's console: `keys.py set NAME`
  login      a command that signs in and writes the file itself
  generated  a token that only connects local services: tools/install.py makes a new one
  state      belongs to an existing instance (service passwords, memory and Kernel credentials): it arrives with that
             instance's state, from the old machine (tools/pull-from-old-machine.sh) or a state bundle

Exit 0 when nothing you have to supply is missing or a stand-in, 1 otherwise.
"""
import getpass, json, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from install import PLACEHOLDER  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
HOME = Path.home()
YOURS = ('paste', 'login')      # only the user can supply these


def secrets():
    return json.loads((REPO / 'manifest/components.json').read_text())['secrets']


def state(path):
    if path.is_dir():
        return 'present' if any(path.iterdir()) else 'missing'
    if not path.is_file():
        return 'missing'
    try:
        return 'stand-in' if PLACEHOLDER.encode() in path.read_bytes()[:4096] else 'present'
    except OSError:
        return 'unreadable'


def how_to(entry):
    if entry['how'] == 'paste':
        return f'python3 tools/keys.py set {entry["name"]}'
    if entry['how'] == 'login':
        return f'run: {entry["command"]}'
    if entry['how'] == 'generated':
        return 'made by tools/install.py'
    return 'comes with the instance state'


def status():
    need = 0
    print(f'{"state":9} {"how":10} path  —  what to do')
    for entry in secrets():
        found = state(HOME / entry['path'])
        if entry['how'] in YOURS and found != 'present':
            need += 1
        mark = found if found == 'present' else found.upper()
        print(f'{mark:9} {entry["how"]:10} {entry["path"]}  —  {entry["note"]}' + ('' if found == 'present' else f'  →  {how_to(entry)}'))
    print(f'\n{need} key(s) or login(s) still for you to supply' if need else '\nevery key and login you supply is present')
    return 1 if need else 0


def set_key(name):
    entry = next((e for e in secrets() if e.get('name') == name), None)
    if not entry:
        names = ', '.join(e['name'] for e in secrets() if e.get('name'))
        raise SystemExit(f'no API key is called {name!r}; the keys you can set: {names}')
    value = getpass.getpass(f'{entry["note"]} (input hidden): ').strip()
    if not value:
        raise SystemExit('nothing entered; nothing written')
    write_key(entry, value)


def ask(question):
    try:
        return input(question + ' [Y/n] ').strip().lower() in ('', 'y', 'yes')
    except EOFError:
        return False


def setup():
    """Every key and login only the user can supply, in one pass. Nothing is printed of what is typed."""
    import shutil, subprocess
    if not sys.stdin.isatty():
        raise SystemExit('keys.py setup asks questions: run it in a terminal')
    print('Keys and logins for this machine. Enter on an empty key skips it; you can come back with keys.py setup.\n')
    if shutil.which('gh') and subprocess.run(['gh', 'auth', 'status'], capture_output=True).returncode != 0:
        if ask('GitHub is not signed in (the snapshot\'s packs are in a private repository). Sign in now?'):
            subprocess.run(['gh', 'auth', 'login'])
    done = set()
    for entry in secrets():
        if entry['how'] not in YOURS or state(HOME / entry['path']) == 'present':
            continue
        if entry['how'] == 'paste':
            print(f'{entry["note"]}  ({entry["path"]})')
            value = getpass.getpass('  key (hidden, Enter skips): ').strip()
            if value:
                write_key(entry, value)
            else:
                print('  skipped')
        elif entry['command'] not in done:
            done.add(entry['command'])
            if ask(f'{entry["note"]}: run `{entry["command"]}` now?'):
                subprocess.run(entry['command'], shell=True)
    print()
    return status()


def write_key(entry, value):
    path = HOME / entry['path']
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f'.{path.name}.new')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as handle:
        handle.write(value + '\n')
    os.replace(tmp, path)
    print(f'  written: {entry["path"]} (mode 0600)')


def main():
    if len(sys.argv) == 2 and sys.argv[1] == 'setup':
        sys.exit(setup())
    if len(sys.argv) == 3 and sys.argv[1] == 'set':
        set_key(sys.argv[2])
    elif len(sys.argv) == 1:
        sys.exit(status())
    else:
        raise SystemExit(__doc__)


if __name__ == '__main__':
    main()
